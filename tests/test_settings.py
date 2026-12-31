"""Strict settings and the one loader every command uses."""

from __future__ import annotations

import io
import json
import sys
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from llm_preflight import (
    attestation,
    catalog,
    client,
    contract_draft,
    migrate,
    plan,
    pricing,
    runner,
)
from llm_preflight.cli import main
from llm_preflight.commands import init as init_command
from llm_preflight.commands import run as run_command
from llm_preflight.config import (
    load_config,
    load_prepared_config,
    select_custom_prompt,
    validate_config_shape,
)
from llm_preflight.contracts import profile_request_options
from llm_preflight.mcp import _response

pytestmark = pytest.mark.usefixtures("own_results")


def _base() -> dict[str, Any]:
    return {
        "prompt": "hi",
        "models": [
            {
                "provider": "mock",
                "model": "m",
                "response": "ok",
                "input_cost_per_million": 0,
                "output_cost_per_million": 0,
            }
        ],
        "repetitions": 1,
        "warmups": 0,
    }


def _write(tmp_path: Path, config: dict[str, Any]) -> Path:
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def cli(*argv: str) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "argv", ["llm-preflight", *argv])
        main()


def mock_run(*argv: str) -> None:
    """A mock run is never live evidence, so it exits 3."""
    with pytest.raises(SystemExit) as caught:
        cli(*argv)
    assert caught.value.code == 3


def _exit_and_error(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> tuple[object, str]:
    with pytest.raises(SystemExit) as caught:
        cli(*argv)
    return caught.value.code, capsys.readouterr().err


def _assert_gate_refuses(
    path: Path, capsys: pytest.CaptureFixture[str], message: str
) -> None:
    """Exit 3 alone proves nothing: `gate` also exits 3 when it has no record."""
    with pytest.raises(SystemExit) as caught:
        cli("gate", str(path), "--records", str(path.parent), "--json")
    assert caught.value.code == 3
    assert message in json.loads(capsys.readouterr().out)["why"]


_UNKNOWN = [
    ({"repetition": 1}, "repetition"),
    ({"request": {"max_token": 9}}, "request.max_token"),
    ({"request": {"retry": {"attempts": 1}}}, "request.retry.attempts"),
    ({"prompts": [{"name": "a", "prompt": "b", "sytem": "c"}]}, "prompts[0].sytem"),
    ({"api_key": "x"}, "api_key"),
    ({"models": [{"model": "m", "apikey_env": "X"}]}, "models[0].apikey_env"),
    ({"aliases": {"a": {"model": "m", "urls": "x"}}}, "aliases.a.urls"),
    ({"discovery": [{"provider": "openai", "max": 1}]}, "discovery[0].max"),
    ({"environments": {"ci": {"warmup": 0}}}, "environments.ci.warmup"),
    (
        {"models": [{"model": "m", "pricing_tiers": [{"up_to_input_token": 1}]}]},
        "models[0].pricing_tiers[0].up_to_input_token",
    ),
    (
        {"models": [{"model": "m", "pricing_metadata": {"sorce": "x"}}]},
        "models[0].pricing_metadata.sorce",
    ),
    (
        {"aliases": {"a": {"model": "m", "pricing_tiers": [{"input": 1}]}}},
        "aliases.a.pricing_tiers[0].input",
    ),
    (
        {
            "environments": {
                "ci": {"models": [{"model": "m", "pricing_metadata": {"asof": "x"}}]}
            }
        },
        "environments.ci.models[0].pricing_metadata.asof",
    ),
]


@pytest.mark.parametrize(("extra", "setting"), _UNKNOWN)
def test_unknown_setting_is_refused(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: dict[str, Any],
    setting: str,
) -> None:
    path = _write(tmp_path, {**_base(), **extra})

    code, error = _exit_and_error([str(path), "--dry-run"], capsys)

    assert code == 2
    assert f"unknown setting '{setting}'" in error


def test_underscore_names_and_provider_owned_objects_are_not_checked(
    tmp_path: Path,
) -> None:
    config = _base()
    config["_note"] = 1
    config["aliases"] = {"_comment": "why"}
    config["request"] = {"provider_options": {"openai": {"anything": True}}}
    config["models"][0].update(
        _why="x", headers={"x-any": "1"}, capabilities={"new": 1}
    )

    load_prepared_config(_write(tmp_path, config))


def _tiers(tiers: object, setting: str) -> tuple[dict[str, Any], str]:
    return {"models": [{"model": "m", "pricing_tiers": tiers}]}, setting


_ENDLESS = {"initial_delay_seconds": 1e10, "max_delay_seconds": 1e10}
# The client reads a NaN cap as 0, so neither delay is ever waited.
_NAN_CAP = {"initial_delay_seconds": 1e10, "max_delay_seconds": float("nan")}

_WRONG = [
    ({"repetitions": "5"}, "repetitions"),
    ({"warmups": True}, "warmups"),
    ({"concurrency": None}, "concurrency"),
    ({"timeout_seconds": "30"}, "timeout_seconds"),
    ({"max_requests": "50"}, "max_requests"),
    ({"max_estimated_cost_usd": None}, "max_estimated_cost_usd"),
    ({"require_current_pricing": "false"}, "require_current_pricing"),
    ({"save_responses": "false"}, "save_responses"),
    ({"presets": "json"}, "presets"),
    ({"request": None}, "request"),
    ({"request": {"temperature": "0"}}, "request.temperature"),
    ({"request": {"max_output_tokens": None}}, "request.max_output_tokens"),
    ({"request": {"retry": False}}, "request.retry"),
    ({"request": {"retry": {"max_attempts": None}}}, "request.retry.max_attempts"),
    ({"models": [{"provider": "mock", "model": 5}]}, "models[0].model"),
    ({"models": [{"model": "m", "name": ["a"]}]}, "models[0].name"),
    ({"discovery": {"provider": "openai"}}, "discovery"),
    ({"discovery": ["openai"]}, "discovery[0]"),
    ({"discovery": [{"provider": "openai", "limit": [1]}]}, "discovery[0].limit"),
    ({"name": 7}, "name"),
    ({"aliases": []}, "aliases"),
    ({"aliases": {"old": "x"}}, "aliases.old"),
    ({"environments": {"ci": {"warmups": "0"}}}, "environments.ci.warmups"),
    (
        {"models": [{"model": "m", "pricing_metadata": "https://example.com"}]},
        "models[0].pricing_metadata",
    ),
    (
        {"request": {"retry": {"jitter_seconds": 10**400}}},
        "request.retry.jitter_seconds",
    ),
    _tiers({}, "models[0].pricing_tiers"),
    _tiers(["x"], "models[0].pricing_tiers[0]"),
    *(
        _tiers(
            [{"up_to_input_tokens": limit}],
            "models[0].pricing_tiers[0].up_to_input_tokens",
        )
        for limit in ("10", True, 0, -1, 0.5, float("nan"), float("inf"), 10**400)
    ),
    *(
        (
            {"models": [{"model": "m", "pricing_metadata": {key: value}}]},
            f"models[0].pricing_metadata.{key}",
        )
        for key, value in (
            ("source", 1),
            ("as_of", 20261220),
            ("service_tier", ["priority"]),
        )
    ),
    *(
        ({"models": [{"model": "m", "adapter": name}]}, "models[0].adapter")
        for name in ("openai_response", "", None)
    ),
    ({"aliases": {"a": {"model": "m", "adapter": "x"}}}, "aliases.a.adapter"),
    *(
        (
            {"request": {"retry": {"retry_on": words}}},
            f"request.retry.retry_on[{index}]",
        )
        for words, index in (
            (["time_out"], 0),
            (["timeout", "x"], 1),
            (["timeout", 1], 1),
        )
    ),
    *(
        ({"request": {"retry": {"retry_on": value}}}, "request.retry.retry_on")
        for value in ("timeout", None)
    ),
    (
        {
            "prompts": [
                {
                    "name": "p",
                    "prompt": "a",
                    "request": {"retry": {"retry_on": ["x"]}},
                }
            ]
        },
        "prompts[0].request.retry.retry_on[0]",
    ),
    *(
        ({"timeout_seconds": value}, "timeout_seconds")
        for value in (0, -1, float("nan"), float("inf"), 10**400)
    ),
    (
        {"environments": {"ci": {"timeout_seconds": 0}}},
        "environments.ci.timeout_seconds",
    ),
    # Too large for any run to finish.
    *(
        ({key: value}, key)
        for key in ("repetitions", "warmups", "suite_repetitions")
        for value in (10**400, 10**30, 10**12 + 1)
    ),
    (
        {"environments": {"ci": {"repetitions": 10**30}}},
        "environments.ci.repetitions",
    ),
    ({"request": {"max_output_tokens": 10**400}}, "request.max_output_tokens"),
    ({"request": {"max_tokens": 10**400}}, "request.max_tokens"),
    (
        {"request": {"retry": {"max_attempts": 10**400}}},
        "request.retry.max_attempts",
    ),
    ({"max_requests": 10**400}, "max_requests"),
    (
        {
            "prompts": [
                {
                    "name": "p",
                    "prompt": "a",
                    "request": {"max_output_tokens": 10**400},
                }
            ]
        },
        "prompts[0].request.max_output_tokens",
    ),
    *(
        ({"models": [{"model": "m", key: price}]}, f"models[0].{key}")
        for key in (
            "input_cost_per_million",
            "output_cost_per_million",
            "cached_input_cost_per_million",
            "cache_write_input_cost_per_million",
        )
        for price in (10**400, -(10**400))
    ),
    # A bundled price is looked up beside the owner's lone input price.
    *(
        (
            {
                "models": [
                    {
                        "provider": "openai",
                        "model": "gpt-5.4-mini",
                        "input_cost_per_million": price,
                    }
                ]
            },
            "models[0].input_cost_per_million",
        )
        for price in (10**400, -(10**400))
    ),
    *(({"timeout_seconds": value}, "timeout_seconds") for value in (1e10, 9223372037)),
    # The first retry would wait longer than any run.
    ({"request": {"retry": _ENDLESS}}, "request.retry.initial_delay_seconds"),
    (
        {
            "request": {
                "retry": {
                    "initial_delay_seconds": float("inf"),
                    "max_delay_seconds": float("inf"),
                }
            }
        },
        "request.retry.initial_delay_seconds",
    ),
    (
        {
            "request": {
                "retry": {"jitter_seconds": 1e10, "max_delay_seconds": float("inf")}
            }
        },
        "request.retry.jitter_seconds",
    ),
    (
        {"prompts": [{"name": "p", "prompt": "a", "request": {"retry": _ENDLESS}}]},
        "prompts[0].request.retry.initial_delay_seconds",
    ),
    (
        {"environments": {"ci": {"request": {"retry": _ENDLESS}}}},
        "environments.ci.request.retry.initial_delay_seconds",
    ),
]


@pytest.mark.parametrize(("extra", "setting"), _WRONG)
def test_wrong_type_names_the_setting(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: dict[str, Any],
    setting: str,
) -> None:
    path = _write(tmp_path, {**_base(), **extra})

    code, error = _exit_and_error([str(path), "--dry-run"], capsys)

    assert code == 2
    assert f"'{setting}' must be" in error

    reply = _response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "validate_config",
                "arguments": {"config": path.name},
            },
        },
        tmp_path,
    )
    assert f"'{setting}' must be" in json.dumps(reply)

    _assert_gate_refuses(path, capsys, f"'{setting}' must be")


@pytest.mark.parametrize(
    "name", ["max_tokns", "max_output_tokens", "model", "messages"]
)
@pytest.mark.parametrize(
    ("place", "setting"),
    [
        (lambda model: {"models": [model]}, "models[0]"),
        (lambda model: {"aliases": {"a": model}}, "aliases.a"),
        (
            lambda model: {"environments": {"ci": {"models": [model]}}},
            "environments.ci.models[0]",
        ),
    ],
    ids=["models", "aliases", "environments"],
)
def test_unknown_output_limit_name_is_refused(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    place: Any,
    setting: str,
) -> None:
    def no_request(*_: object) -> None:
        raise AssertionError("no request may be sent")

    monkeypatch.setattr(client.MockClient, "run", no_request)
    value = f"{name}-do-not-print" if name == "max_tokns" else name
    model = {**_base()["models"][0], "max_tokens_parameter": value}
    path = _write(tmp_path, {**_base(), **place(model)})
    message = (
        f"'{setting}.max_tokens_parameter' must be "
        '"max_tokens" or "max_completion_tokens"'
    )

    code, error = _exit_and_error([str(path), "--no-save"], capsys)

    assert code == 2
    assert message in error
    assert "do-not-print" not in error
    reply = _response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "validate_config", "arguments": {"config": path.name}},
        },
        tmp_path,
    )
    assert f"'{setting}.max_tokens_parameter' must be" in json.dumps(reply)
    assert "do-not-print" not in json.dumps(reply)
    _assert_gate_refuses(path, capsys, message)


@pytest.mark.parametrize("name", ["max_tokens", "max_completion_tokens"])
def test_both_output_limit_names_load(tmp_path: Path, name: str) -> None:
    config = _base()
    config["models"][0]["max_tokens_parameter"] = name

    loaded = load_prepared_config(_write(tmp_path, config))

    assert loaded["models"][0]["max_tokens_parameter"] == name


def _priced_under_a_limit(limit_name: str) -> dict[str, Any]:
    """$1 per million up to 10 input tokens, then $1000, under a $0.10 limit."""
    config = _base()
    config["prompt"] = "word " * 2000
    config["max_estimated_cost_usd"] = 0.1
    config["models"][0].update(
        input_cost_per_million=1,
        output_cost_per_million=1,
        pricing_tiers=[
            {limit_name: 10, "input_cost_per_million": 1, "output_cost_per_million": 1},
            {"input_cost_per_million": 1000, "output_cost_per_million": 1000},
        ],
    )
    return config


@pytest.mark.parametrize(
    ("limit_name", "message"),
    [
        ("up_to_input_tokens", "max_estimated_cost_usd"),
        (
            "up_to_input_token",
            "unknown setting 'models[0].pricing_tiers[0].up_to_input_token'",
        ),
    ],
    ids=["spelt", "misspelt"],
)
def test_misspelt_tier_limit_is_refused_under_a_cost_limit(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    limit_name: str,
    message: str,
) -> None:
    def no_request(*_: object) -> None:
        raise AssertionError("no request may be sent")

    monkeypatch.setattr(client.MockClient, "run", no_request)
    path = _write(tmp_path, _priced_under_a_limit(limit_name))

    code, error = _exit_and_error([str(path), "--no-save"], capsys)

    assert code == 2
    assert message in error


def test_valid_price_settings_load(tmp_path: Path) -> None:
    metadata = dict.fromkeys(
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
        "x",
    )
    rate = {"input_cost_per_million": 1, "output_cost_per_million": 1}
    tiers: list[Any] = [
        {"up_to_input_tokens": 10, "_note": 1, **rate},
        {"up_to_input_tokens": 100000.0, "cached_input_cost_per_million": None},
        {"up_to_input_tokens": None, "cache_write_input_cost_per_million": 1},
    ]
    config = _base()
    model = config["models"][0]
    config["models"] = [
        {**model, "pricing_tiers": tiers, "pricing_metadata": {**metadata, "_n": 1}},
        {**model, "name": "b", "pricing_tiers": None, "pricing_metadata": None},
        {**model, "name": "c", "pricing_tiers": [], "pricing_metadata": {}},
        {**model, "name": "d", "pricing_metadata": dict.fromkeys(metadata)},
    ]

    assert load_prepared_config(_write(tmp_path, config))


def test_every_bundled_price_row_loads() -> None:
    rows = [{"provider": p, "model": m} for p, m in pricing.PUBLIC_PRICING]

    priced = pricing.resolve_pricing(rows)["models"]

    pricing.require_valid_prices(priced)
    assert any(row.get("pricing_tiers") for row in priced)
    validate_config_shape({"prompt": "hi", "models": priced})


def _assert_refused_before_a_request(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    extra: dict[str, Any],
    message: str,
) -> None:
    def no_request(*_: object) -> None:
        raise AssertionError("no request may be sent")

    monkeypatch.setattr(client.MockClient, "run", no_request)
    path = _write(tmp_path, {**_base(), **extra})

    code, error = _exit_and_error([str(path), "--no-save"], capsys)

    assert code == 2
    assert message in error
    reply = _response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "validate_config", "arguments": {"config": path.name}},
        },
        tmp_path,
    )
    assert message in json.dumps(reply)
    _assert_gate_refuses(path, capsys, message)


def _rule_in(place: str, validation: dict[str, Any]) -> dict[str, Any]:
    if place == "top":
        return {"validation": validation}
    return {"prompts": [{"name": "p", "prompt": "hi", "validation": validation}]}


@pytest.mark.parametrize("place", ["top", "prompt"])
@pytest.mark.parametrize("exact", [1, None, "", "  ", [], True])
def test_exact_must_be_text(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    place: str,
    exact: object,
) -> None:
    _assert_refused_before_a_request(
        tmp_path,
        capsys,
        monkeypatch,
        _rule_in(place, {"exact": exact}),
        ".exact must be a non-empty string",
    )


@pytest.mark.parametrize("place", ["top", "prompt"])
@pytest.mark.parametrize("golden", ["", "  ", "\n\t", "\u00a0"])
def test_blank_golden_is_refused(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    place: str,
    golden: str,
) -> None:
    _assert_refused_before_a_request(
        tmp_path,
        capsys,
        monkeypatch,
        _rule_in(place, {"golden": golden}),
        ".golden must be a non-empty string",
    )


@pytest.mark.parametrize("place", ["top", "prompt"])
@pytest.mark.parametrize(
    ("values", "index"),
    [
        ([" "], 0),
        (["billing", ""], 1),
        (["billing", "  "], 1),
        (["billing", 1], 1),
    ],
)
def test_blank_allowed_value_is_named(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    place: str,
    values: list[object],
    index: int,
) -> None:
    _assert_refused_before_a_request(
        tmp_path,
        capsys,
        monkeypatch,
        _rule_in(place, {"allowed_values": values}),
        f".allowed_values[{index}] must be a non-empty string",
    )


@pytest.mark.parametrize(
    "rule", [{"golden": " billing "}, {"allowed_values": ["billing", " technical "]}]
)
def test_padded_expected_values_load(tmp_path: Path, rule: dict[str, Any]) -> None:
    assert load_prepared_config(_write(tmp_path, {**_base(), "validation": rule}))


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf"), 10**400])
@pytest.mark.parametrize(
    ("key", "message"),
    [
        ("numeric_answer", ".numeric_answer must be a finite number"),
        ("numeric_tolerance", ".numeric_tolerance must be a finite number of zero"),
    ],
)
def test_numeric_rules_must_be_finite(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    message: str,
    number: float,
) -> None:
    rule = {"numeric_answer": 1, key: number}

    _assert_refused_before_a_request(
        tmp_path, capsys, monkeypatch, _rule_in("top", rule), message
    )


@pytest.mark.parametrize("flags", [["--dry-run"], ["--no-save"]], ids=["plan", "run"])
def test_a_null_prompt_is_not_a_prompt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    path = _write(tmp_path, {**_base(), "prompt": None})

    code, error = _exit_and_error([str(path), *flags], capsys)

    assert code == 2
    assert "'prompt' must be a string, got null" in error


def test_a_wrong_value_is_not_echoed(tmp_path: Path) -> None:
    config = {**_base(), "request": "sk-secret-value"}

    with pytest.raises(ValueError, match="'request' must be an object") as caught:
        load_config(_write(tmp_path, config))

    assert "sk-secret-value" not in str(caught.value)


def test_huge_suite_repetitions_are_refused_with_tests_selected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the limit this dry run lists requests until memory runs out."""
    path = _write(tmp_path, {**_base(), "suite_repetitions": 10**30})

    code, error = _exit_and_error(
        [str(path), "--dry-run", "--tests", "quick-migration-check"], capsys
    )

    assert code == 2
    assert "'suite_repetitions' must be at most 1e+12" in error


def test_no_request_before_config_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent: list[object] = []

    def record(*args: object, **kwargs: object) -> None:
        sent.append(args)
        raise AssertionError("no request may be sent")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", record)
    monkeypatch.setattr("llm_preflight.transport.open_public_url", record)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = {
        "prompt": "hi",
        "models": [{"provider": "openai", "model": "gpt-5.4-mini"}],
        "discovery": [{"provider": "openai", "limit": 1}],
        "request": {"max_output_token": 1},
    }
    path = _write(tmp_path, config)

    code, error = _exit_and_error([str(path), "--no-save"], capsys)

    assert code == 2
    assert "request.max_output_token" in error
    assert sent == []


def test_gate_and_run_prepare_the_same_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = {
        "prompt": "hi",
        "aliases": {"local": {"provider": "mock", "model": "m", "response": "ok"}},
        "models": ["local"],
        "presets": ["low-latency"],
        "environments": {"ci": {"repetitions": 1, "warmups": 0}},
    }
    path = _write(tmp_path, config)
    seen: dict[str, dict[str, Any]] = {}
    provenance = attestation.provenance

    def gate_reads(config: dict[str, Any], *args: Any) -> Any:
        seen["gate"] = config
        return provenance(config, *args)

    def run_reads(config: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        seen["run"] = config
        raise ValueError("stop here")

    monkeypatch.setattr(attestation, "provenance", gate_reads)
    monkeypatch.setattr(runner, "run_benchmark", run_reads)

    attestation.current_fingerprints(path, {"environment": "ci"})
    _exit_and_error([str(path), "--env", "ci", "--no-save"], capsys)

    def settings(prepared: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in prepared.items() if not k.startswith("_")}

    assert settings(seen["gate"]) == settings(seen["run"])
    assert settings(seen["run"]) == settings(load_prepared_config(path, "ci"))


@pytest.mark.parametrize("retry", [None, True, {}, {"max_attempts": 3}])
def test_planned_attempts_equal_sent_attempts(
    monkeypatch: pytest.MonkeyPatch, retry: object
) -> None:
    attempts: list[int] = []
    request: dict[str, Any] = {"max_output_tokens": 8}
    if retry is not None:
        request["retry"] = retry
    if isinstance(retry, dict):
        retry.update(initial_delay_seconds=0, jitter_seconds=0)
    model = {
        "provider": "openai_compatible",
        "model": "m",
        "base_url": "https://example.com/v1",
    }
    adapter = client.create_client(model, 1)

    def time_out(*args: object) -> None:
        attempts.append(1)
        raise TimeoutError("timed out")

    monkeypatch.setattr(adapter, "_send", time_out)
    monkeypatch.setattr(client.time, "sleep", lambda seconds: None)
    adapter.run("hi", request)

    config = {"prompt": "hi", "request": request, "repetitions": 1, "warmups": 0}
    budget = plan.estimate_budget(config, [model])

    assert budget["possible_requests"] == len(attempts)


@pytest.mark.parametrize(
    "extra",
    [
        {"presets": ["structured"], "request": {"max_tokens": 900}},
        {"presets": ["low-latency"], "request": {"max_tokens": 900}},
    ],
)
def test_explicit_max_tokens_beats_a_preset(
    tmp_path: Path, extra: dict[str, Any]
) -> None:
    prepared = load_prepared_config(_write(tmp_path, {**_base(), **extra}))

    assert client.reply_limit(prepared["request"]) == 900


@pytest.mark.parametrize("consumer", [["raw_json"], {"a": 1}, 5])
def test_a_consumer_that_is_not_a_string_is_a_config_error(
    tmp_path: Path, consumer: object
) -> None:
    validation = {"json_object": True, "consumer": consumer}
    path = _write(tmp_path, {**_base(), "validation": validation})

    with pytest.raises(ValueError, match=r"validation\.consumer is not supported"):
        plan.candidate_plan(path)


@pytest.mark.parametrize("modalities", [5, True, 1.5])
def test_output_modalities_that_are_not_a_list_read_as_not_set(
    tmp_path: Path, modalities: object
) -> None:
    config = _base()
    config["models"][0]["capabilities"] = {"output_modalities": modalities}

    assert plan.candidate_plan(_write(tmp_path, config))["models"]


def _prompt_limit(tmp_path: Path, extra: dict[str, Any]) -> int:
    """The reply limit of a prompt that sets `max_tokens` 900."""
    config = _base()
    del config["prompt"]
    config["prompts"] = [{"name": "p", "prompt": "hi", "request": {"max_tokens": 900}}]
    prepared = load_prepared_config(_write(tmp_path, {**config, **extra}))
    selected = select_custom_prompt(prepared, "p")
    return client.reply_limit(selected["request"])


@pytest.mark.parametrize("preset", ["low-latency", "structured"])
def test_explicit_max_tokens_of_a_prompt_beats_a_preset(
    tmp_path: Path, preset: str
) -> None:
    assert _prompt_limit(tmp_path, {"presets": [preset]}) == 900


@pytest.mark.parametrize("limit", [256, 500])
@pytest.mark.parametrize("presets", [[], ["json"], ["low-latency"]])
def test_a_preset_does_not_decide_whether_the_run_limit_applies(
    tmp_path: Path, limit: int, presets: list[str]
) -> None:
    extra = {"presets": presets, "request": {"max_output_tokens": limit}}

    assert _prompt_limit(tmp_path, extra) == 900


def test_explicit_max_tokens_of_a_prompt_beats_its_own_preset() -> None:
    profile = {
        "_custom_prompt": True,
        "request": {"max_tokens": 900},
        "presets": ["structured"],
    }

    assert client.reply_limit(profile_request_options({}, profile)) == 900


def _two_prompts(preset: str) -> dict[str, Any]:
    """Prompt `own` sets `max_tokens`; prompt `filled` leaves it to the preset."""
    config = _base()
    del config["prompt"]
    config["presets"] = [preset]
    config["prompts"] = [
        {"name": "own", "prompt": "hi", "request": {"max_tokens": 900}},
        {"name": "filled", "prompt": "hi"},
    ]
    return config


@pytest.mark.parametrize("preset", ["low-latency", "structured"])
def test_a_replay_sends_the_limits_of_the_saved_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preset: str
) -> None:
    sent = _record_limits(monkeypatch)
    path = _write(tmp_path, _two_prompts(preset))
    mock_run(str(path), "--tests", "own,filled", "--output-dir", str(tmp_path / "out"))
    result = next((tmp_path / "out").glob("*[0-9a-f].json"))

    mock_run(
        "--replay",
        str(result),
        "--tests",
        "own,filled",
        "--no-save",
        "--trust-result-routes",
    )

    assert sent == [900, 256, 900, 256]


def _record_limits(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    sent: list[int] = []
    run = client.MockClient.run

    def record(self: Any, prompt: str, options: dict[str, Any]) -> dict[str, Any]:
        sent.append(client.reply_limit(options))
        return run(self, prompt, options)

    monkeypatch.setattr(client.MockClient, "run", record)
    return sent


def _saved_run(tmp_path: Path, config: dict[str, Any]) -> dict[str, Any]:
    out = tmp_path / "out"
    mock_run(
        str(_write(tmp_path, config)),
        "--tests",
        "own,filled",
        "--output-dir",
        str(out),
    )
    return json.loads(next(out.glob("*[0-9a-f].json")).read_text(encoding="utf-8"))


@pytest.mark.parametrize("preset", ["low-latency", "structured"])
def test_a_copied_source_config_keeps_the_limit_as_the_presets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preset: str
) -> None:
    source = _saved_run(tmp_path, _two_prompts(preset))["source_config"]
    sent = _record_limits(monkeypatch)

    mock_run(str(_write(tmp_path, source)), "--tests", "own,filled", "--no-save")

    assert sent == [900, 256]


@pytest.mark.parametrize("preset", ["low-latency", "structured"])
def test_removing_the_preset_from_a_copied_source_config_removes_its_limit(
    tmp_path: Path, preset: str
) -> None:
    source = _saved_run(tmp_path, _two_prompts(preset))["source_config"]
    del source["presets"]

    loaded = load_prepared_config(_write(tmp_path, source))

    assert "max_output_tokens" not in loaded.get("request", {})


@pytest.mark.parametrize(
    ("name", "limit"), [("max_output_tokens", 256), ("max_tokens", 300)]
)
def test_your_own_limit_stays_in_source_config(
    tmp_path: Path, name: str, limit: int
) -> None:
    config = _two_prompts("low-latency")
    config["request"] = {name: limit}

    assert _saved_run(tmp_path, config)["source_config"]["request"][name] == limit


@pytest.mark.parametrize("marked", [True, False])
@pytest.mark.parametrize("preset", ["low-latency", "structured"])
def test_a_replay_of_an_earlier_result_sends_the_same_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preset: str, marked: bool
) -> None:
    earlier = _saved_run(tmp_path, _two_prompts(preset))
    earlier["source_config"].setdefault("request", {})["max_output_tokens"] = 256
    if not marked:
        del earlier["settings"]["preset_output_limit"]
    path = tmp_path / "earlier.json"
    path.write_text(json.dumps(earlier), encoding="utf-8")
    sent = _record_limits(monkeypatch)

    mock_run(
        "--replay",
        str(path),
        "--tests",
        "own,filled",
        "--no-save",
        "--trust-result-routes",
    )

    # without the marker the recorded 256 reads as the run's own, as before
    assert sent == ([900, 256] if marked else [256, 256])


def test_preset_on_a_non_object_provider_option_is_a_config_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = {
        **_base(),
        "presets": ["json"],
        "request": {"provider_options": {"gemini": {"generationConfig": []}}},
    }

    code, error = _exit_and_error([str(_write(tmp_path, config)), "--dry-run"], capsys)

    assert code == 2
    assert "request.provider_options.gemini.generationConfig" in error


def test_every_config_the_tool_writes_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    written: list[Path] = []

    def write(name: str, config: dict[str, Any]) -> Path:
        path = tmp_path / name
        path.write_text(json.dumps(config), encoding="utf-8")
        written.append(path)
        return path

    write("starter.json", init_command.starter_config())
    for provider, defaults in client.PROVIDER_DEFAULTS.items():
        if provider in {"mock", "openai_compatible", "foundry", "bedrock"}:
            continue
        write(
            f"{provider}.json",
            init_command._provider_starter_config(
                provider, "model-id", defaults["api_key_env"], ".env.local"
            ),
        )
    watch = write("local-watch.json", _base())
    mock_run(str(watch), "--json", "--output-dir", "results")
    capsys.readouterr()
    result = next((tmp_path / "results").glob("*[0-9a-f].json"))
    write("source.json", json.loads(result.read_text())["source_config"])
    prepared = load_prepared_config(watch)
    rows = [{"provider": "mock", "model": "next"}]
    write("candidate.json", migrate._candidate_config(prepared, rows))
    draft = contract_draft.build_report(
        Path(__file__).parent.parent / "examples" / "contract-draft"
    )
    write("draft.json", draft["config"])

    for path in written:
        load_prepared_config(path)
    mock_run("--replay", str(result), "--no-save", "--trust-result-routes")


@pytest.mark.parametrize(
    "path",
    sorted(
        path
        for path in Path(__file__).parent.parent.glob("examples/**/*.json")
        if '"models"' in path.read_text(encoding="utf-8")
        and '"prompt' in path.read_text(encoding="utf-8")
        and "reports" not in path.parts
    ),
    ids=lambda path: path.name,
)
def test_every_example_config_loads(path: Path) -> None:
    load_prepared_config(path)


_LISTED = {
    "id": "gpt-x",
    "name": "models/gemini-x",
    "created": 1,
    "owned_by": "x",
    "display_name": "X",
    "created_at": "2026-01-01",
    "supportedGenerationMethods": ["generateContent"],
    "endpoints": ["chat"],
    "pricing": {"prompt": "0.000001", "completion": "0.000002"},
    "architecture": {"output_modalities": ["text"]},
    "context_length": 1000,
}


@pytest.mark.parametrize("provider", sorted(catalog.DISCOVERERS))
def test_every_discovered_row_loads(
    monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    """`--catalog` prints these rows for a user to paste into a config."""
    payload = {"data": [_LISTED], "models": [_LISTED]}
    monkeypatch.setattr(catalog, "_get_json", lambda *args, **kwargs: payload)
    for defaults in client.PROVIDER_DEFAULTS.values():
        if key := defaults.get("api_key_env"):
            monkeypatch.setenv(key, "test-key")
    source = {"provider": provider, "limit": 1}
    if provider == "openai_compatible":
        source["base_url"] = "https://example.com/v1"

    rows = run_command._catalog_output(catalog.resolve_models({"discovery": [source]}))

    assert rows
    validate_config_shape({"prompt": "hi", "models": rows, "discovery": []})


_RETRY_WORDS = [
    "rate_limit",
    "timeout",
    "transient_provider",
    "network",
    "provider_error",
    "credentials",
    "not_found",
    "unsupported_parameter",
]
_ADAPTERS = [
    "openai_responses",
    "openai_compatible_chat",
    "openrouter_chat",
    "xai_chat",
    "cohere_chat",
    "anthropic_messages",
    "gemini_generate_content",
]


@pytest.mark.parametrize(
    ("extra", "refusal"),
    [
        (
            {"models": [{**_base()["models"][0], "adapter": "do-not-print"}]},
            "'models[0].adapter' must be",
        ),
        (
            {"request": {"retry": {"retry_on": ["timeout", "do-not-print"]}}},
            "'request.retry.retry_on[1]' must be one of " + ", ".join(_RETRY_WORDS),
        ),
        ({"timeout_seconds": 0}, "'timeout_seconds' must be"),
        ({"timeout_seconds": 1e10}, "'timeout_seconds' must be"),
        (
            {"request": {"retry": _ENDLESS}},
            "'request.retry.initial_delay_seconds' must be at most 9000000000",
        ),
        (
            {
                "models": [
                    _base()["models"][0],
                    {
                        "provider": "openai",
                        "model": "m",
                        "adapter": "anthropic_messages",
                    },
                ]
            },
            "'models[1].adapter' is on the wrong provider",
        ),
    ],
    ids=[
        "adapter",
        "retry_on",
        "timeout_seconds",
        "huge_timeout",
        "huge_retry_wait",
        "wrong_pair",
    ],
)
def test_bad_run_settings_send_no_request(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    extra: dict[str, Any],
    refusal: str,
) -> None:
    def no_request(*_: object) -> None:
        raise AssertionError("no request may be sent")

    monkeypatch.setattr(client.MockClient, "run", no_request)
    path = _write(tmp_path, {**_base(), **extra})

    code, error = _exit_and_error([str(path), "--no-save"], capsys)

    assert code == 2
    assert refusal in error
    assert "do-not-print" not in error


@pytest.mark.parametrize(
    "extra",
    [
        *({"models": [{**_base()["models"][0], "adapter": a}]} for a in _ADAPTERS),
        *({"request": {"retry": {"retry_on": [word]}}} for word in _RETRY_WORDS),
        {"request": {"retry": {"retry_on": _RETRY_WORDS}}},
        {"request": {"retry": {"retry_on": []}}},
        {"timeout_seconds": 0.5},
        {"timeout_seconds": 120},
        {"timeout_seconds": 9223372036},
        # Loaded only: a plan this long does not fit in memory.
        {"repetitions": 10**12},
        {"request": {"max_output_tokens": 10**308}},
        {"request": {"retry": {"max_attempts": 10**308}}},
        {"concurrency": 10**30},
        {"request": {"retry": {**_ENDLESS, "max_attempts": 1}}},
        {"request": {"retry": {**_ENDLESS, "retry_on": []}}},
        {"request": {"retry": {"initial_delay_seconds": 1e10}}},
        {"request": {"retry": {"max_delay_seconds": float("inf"), "max_attempts": 40}}},
        {"request": {"retry": {"backoff_multiplier": 1e308}}},
        {"request": {"retry": {"max_attempts": 5000}}},
        {"request": {"retry": _NAN_CAP}},
        {
            "request": {
                "retry": {"jitter_seconds": 1e10, "max_delay_seconds": float("nan")}
            }
        },
        {"prompts": [{"name": "p", "prompt": "a", "request": {"retry": _NAN_CAP}}]},
        {"environments": {"ci": {"request": {"retry": _NAN_CAP}}}},
        {"request": {"retry": {**_ENDLESS, "max_delay_seconds": 9_000_000_000}}},
    ],
    ids=lambda extra: json.dumps(extra)[:60],
)
def test_valid_run_settings_load(tmp_path: Path, extra: dict[str, Any]) -> None:
    load_prepared_config(_write(tmp_path, {**_base(), **extra}))


_CHAT = ("openai_compatible_chat", "openrouter_chat", "xai_chat")
_PAIRS = {
    **dict.fromkeys(
        (
            "openai",
            "openrouter",
            "xai",
            "deepseek",
            "qwen",
            "zai",
            "openai_compatible",
        ),
        ("openai_responses", *_CHAT),
    ),
    "anthropic": ("anthropic_messages",),
    "gemini": ("gemini_generate_content",),
    "cohere": ("cohere_chat",),
    **dict.fromkeys(
        ("moonshot", "minimax", "mistral", "meta", "foundry", "bedrock"),
        ("openai_compatible_chat",),
    ),
}


@pytest.mark.parametrize(
    ("provider", "adapter"),
    [
        (provider, adapter)
        for provider, allowed in _PAIRS.items()
        for adapter in _ADAPTERS
        if adapter not in allowed
    ],
)
def test_wrong_provider_adapter_is_refused_on_load(
    tmp_path: Path, provider: str, adapter: str
) -> None:
    model = {"provider": provider, "model": "m", "adapter": adapter}

    with pytest.raises(ValueError, match=r"'models\[0\]\.adapter' is on the wrong"):
        load_config(_write(tmp_path, {"prompt": "hi", "models": [model]}))


@pytest.mark.parametrize(
    ("provider", "adapter"),
    [
        *((name, adapter) for name, allowed in _PAIRS.items() for adapter in allowed),
        *((name, None) for name in _PAIRS),
        *(("my-gateway", adapter) for adapter in _ADAPTERS),
        *(("mock", adapter) for adapter in _ADAPTERS),
    ],
)
def test_valid_provider_adapter_pairs_load(
    tmp_path: Path, provider: str, adapter: str | None
) -> None:
    model = {"provider": provider, "model": "m"}
    if adapter:
        model["adapter"] = adapter

    load_config(_write(tmp_path, {"prompt": "hi", "models": [model]}))


def _pair(provider: str | None, adapter: str, **extra: str) -> dict[str, str]:
    named = {"provider": provider} if provider else {}
    return {**named, "model": "m", "adapter": adapter, **extra}


_WRONG_PAIRS = [
    ({"models": [_pair("openai", "anthropic_messages")]}, "models[0]"),
    ({"models": [_pair("anthropic", "openai_responses")]}, "models[0]"),
    ({"models": [_pair("gemini", "openai_responses")]}, "models[0]"),
    ({"models": [_pair("anthropic", "openai_compatible_chat")]}, "models[0]"),
    ({"models": [_pair("cohere", "openai_responses")]}, "models[0]"),
    ({"models": [_pair(None, "anthropic_messages")]}, "models[0]"),
    ({"aliases": {"a": _pair("openai", "cohere_chat")}}, "aliases.a"),
    (
        {"environments": {"ci": {"models": [_pair("openai", "cohere_chat")]}}},
        "environments.ci.models[0]",
    ),
]


@pytest.mark.parametrize(("extra", "where"), _WRONG_PAIRS)
def test_wrong_provider_adapter_is_refused_by_every_surface(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: dict[str, Any],
    where: str,
) -> None:
    path = _write(tmp_path, {**_base(), **extra})
    message = f"'{where}.adapter' is on the wrong provider"

    for mode in ("--dry-run", "--doctor"):
        code, error = _exit_and_error([str(path), mode], capsys)
        assert code == 2
        assert message in error

    for tool in ("validate_config", "dry_run_plan", "run_preflight"):
        reply = _response(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": {"config": path.name}},
            },
            tmp_path,
        )
        assert message in json.dumps(reply)

    _assert_gate_refuses(path, capsys, message)


@pytest.mark.parametrize("provider", ["anthropic", "gemini"])
def test_responses_on_a_gateway_still_loads(tmp_path: Path, provider: str) -> None:
    model = _pair(
        provider, "openai_responses", base_url="https://gateway.example.com/v1"
    )

    loaded = load_config(_write(tmp_path, {"prompt": "hi", "models": [model]}))

    sender = client.create_client(loaded["models"][0], 1)
    assert isinstance(sender, client.OpenAIResponsesClient)


@pytest.mark.parametrize(
    ("provider", "base_url"),
    [
        ("anthropic", ""),
        ("gemini", ""),
        ("anthropic", "https://API.Anthropic.com./v1"),
        ("gemini", "https://Generativelanguage.GoogleAPIs.com./v1beta/openai"),
    ],
)
def test_responses_at_the_providers_own_host_is_refused(
    tmp_path: Path, provider: str, base_url: str
) -> None:
    model = _pair(provider, "openai_responses", base_url=base_url)

    with pytest.raises(ValueError, match="on the wrong provider"):
        load_config(_write(tmp_path, {"prompt": "hi", "models": [model]}))


def test_every_catalog_adapter_name_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    """A new adapter name in the catalog must not be refused in a config."""
    ids = ("gpt-x", "deepseek-x", "qwen-x", "kimi-k3.1-pro", "grok-x", "claude-x")
    rows = [{**_LISTED, "id": model_id} for model_id in ids]
    payload = {"data": rows, "models": rows}
    monkeypatch.setattr(catalog, "_get_json", lambda *args, **kwargs: payload)
    for defaults in client.PROVIDER_DEFAULTS.values():
        if key := defaults.get("api_key_env"):
            monkeypatch.setenv(key, "test-key")
    reported = set()
    for provider, discover in catalog.DISCOVERERS.items():
        source = {"provider": provider, "limit": len(ids)}
        if provider == "openai_compatible":
            source["base_url"] = "https://example.com/v1"
        for row in discover(source):
            if adapter := (row.get("capabilities") or {}).get("adapter"):
                reported.add((provider, adapter))

    assert {adapter for _, adapter in reported} == set(_ADAPTERS)
    for provider, adapter in reported:
        model = {"provider": provider, "model": "m", "adapter": adapter}
        validate_config_shape({"models": [model]})


@pytest.mark.parametrize(
    ("failure", "word"),
    [
        (429, "rate_limit"),
        (408, "timeout"),
        (500, "transient_provider"),
        (OSError("connection reset"), "network"),
        (400, "provider_error"),
        (401, "credentials"),
        (404, "not_found"),
        (ValueError("unsupported parameter"), "unsupported_parameter"),
    ],
    ids=_RETRY_WORDS,
)
def test_each_retry_word_retries_its_failure(
    monkeypatch: pytest.MonkeyPatch, failure: int | Exception, word: str
) -> None:
    def fail(*_: object) -> None:
        if isinstance(failure, Exception):
            raise failure
        url = "https://example.com"
        raise urllib.error.HTTPError(url, failure, "no", Message(), io.BytesIO())

    monkeypatch.setattr(client.MockClient, "_send", fail)
    monkeypatch.setattr(client.MockClient, "run", client.ProviderClient.run)
    retry = {"retry_on": [word], "initial_delay_seconds": 0, "jitter_seconds": 0}

    result = client.MockClient(
        {"model": "m", "base_url": "https://example.com"}, 1
    ).run("hi", {"retry": retry})

    assert result["retry_reasons"] == [word]
    assert result["failure_category"] == word


_OLD_MODEL = {"provider": "openai", "model": "gpt-4"}


@pytest.mark.parametrize("flags", [[], ["--ci"], ["--output", "candidate.json"]])
@pytest.mark.parametrize(
    ("extra", "setting"),
    [
        ({"repetition": 1}, "repetition"),
        ({"concurrency": "x"}, "concurrency"),
        ({"models": [{**_OLD_MODEL, "apikey_env": "X"}]}, "models[0].apikey_env"),
        ({"environments": {"ci": {"warmup": 1}}}, "environments.ci.warmup"),
    ],
)
def test_migrate_refuses_a_loose_source_config(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    extra: dict[str, Any],
    setting: str,
) -> None:
    path = _write(tmp_path, {"prompt": "hi", "models": [_OLD_MODEL], **extra})

    code, error = _exit_and_error(["migrate", str(path), *flags], capsys)

    assert code == 2
    assert f"'{setting}'" in error
    assert not (tmp_path / "candidate.json").exists()


@pytest.mark.parametrize(
    ("model_id", "provider", "options"),
    [
        ("command-light", "cohere", {"service_tier": ["x"]}),
        ("mistral-large-4", "mistral", {"service_tier": ["x"]}),
        ("claude-fable-5-1", "anthropic", {"tool_choice": {"type": ["x"]}}),
        ("kimi-k3.1-pro", "moonshot", {"reasoning_effort": []}),
        ("MiniMax-M3", "minimax", {"thinking": {"type": ["x"]}}),
        ("MiniMax-M3", "minimax", {"reasoning_effort": []}),
    ],
)
def test_a_list_where_a_provider_option_is_a_word_is_a_config_error(
    tmp_path: Path, model_id: str, provider: str, options: dict[str, Any]
) -> None:
    config = {
        "prompt": "hi",
        "models": [{"provider": provider, "model": model_id}],
        "request": {"provider_options": {provider: options}},
    }

    with pytest.raises(ValueError):
        plan.candidate_plan(_write(tmp_path, config))


def test_a_list_as_glm_reasoning_effort_is_a_config_error() -> None:
    adapter = client.create_client({"provider": "zai", "model": "glm-5.3"}, 1)

    with pytest.raises(ValueError, match="reasoning effort"):
        adapter.body("hi", {"provider_options": {"zai": {"reasoning_effort": []}}})


_MOCK = {"provider": "mock", "model": "m", "response": "ok"}


@pytest.mark.parametrize(
    ("extra", "environment", "message"),
    [
        ({"environments": {"_note": "why"}}, "_note", "environments._note"),
        (
            {"aliases": {"_note": "why"}, "models": ["_note"]},
            None,
            "unknown alias '_note'",
        ),
        ({"environments": {"ci": {"models": ["gone"]}}}, "ci", "unknown alias 'gone'"),
        (
            {"environments": {"ci": {"models": [{"provider": "mock"}]}}},
            "ci",
            "models[0] requires 'model'",
        ),
        (
            {"aliases": {"a": {"provider": "mock"}}, "models": ["a"]},
            None,
            "aliases.a requires 'model'",
        ),
        (
            {"environments": {"ci": {"prompts": [{"prompt": "hi"}]}}},
            "ci",
            "prompts[0] requires 'name'",
        ),
        (
            {"environments": {"ci": {"prompts": [{"name": "p"}]}}},
            "ci",
            "prompts[0] requires a non-empty 'prompt'",
        ),
    ],
)
def test_an_overlay_or_alias_that_leaves_a_key_out_is_a_config_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: dict[str, Any],
    environment: str | None,
    message: str,
) -> None:
    path = _write(tmp_path, {"prompt": "hi", "models": [_MOCK], **extra})
    flags = ["--env", environment] if environment else []

    code, error = _exit_and_error([str(path), *flags, "--dry-run"], capsys)

    assert code == 2
    assert message in error


def test_pricing_refresh_keeps_a_prompt_file_config_loadable(tmp_path: Path) -> None:
    (tmp_path / "p.txt").write_text("hi", encoding="utf-8")
    config = _base()
    del config["prompt"]
    config["prompts"] = [{"name": "p", "prompt_file": "p.txt"}]
    path = _write(tmp_path, config)

    cli("pricing-refresh", str(path), "--write", "--offline")

    assert json.loads(path.read_text())["prompts"] == config["prompts"]
    load_config(path)


def _priced_at(price: object) -> dict[str, Any]:
    return {
        "provider": "openai_compatible",
        "model": "local",
        "base_url": "https://example.com/v1",
        "input_cost_per_million": price,
        "output_cost_per_million": 1,
    }


_PROMPT = {"name": "p", "prompt": "a"}
_PASSING = {"name": "a", "response": "{}", "expect": "pass"}
_FAILING = {"name": "b", "response": "x", "expect": "fail"}

# Wrong values the settings table does not hold; a run refuses them too.
_REFUSED_ON_LOAD = [
    (
        {"validation": {"json_object": True, "allow_fenced_json": "yes"}},
        "allow_fenced_json",
    ),
    ({"validation": {"json_object": True, "consumer": ["raw_json"]}}, "consumer"),
    ({"validation": {"nope": 1}}, "nope"),
    ({"validation": {"exact": 1}}, "exact"),
    ({"validation": {"numeric_answer": float("nan")}}, "numeric_answer"),
    ({"validation": {"golden": " "}}, "golden"),
    ({"validation": {"allowed_values": ["a", " "]}}, "allowed_values[1]"),
    ({"presets": ["nope"]}, "nope"),
    ({"warmups": -1}, "warmups"),
    ({"timeout_seconds": 0}, "timeout_seconds"),
    ({"timeout_seconds": 1e10}, "timeout_seconds"),
    ({"request": {"retry": _ENDLESS}}, "initial_delay_seconds"),
    ({"repetitions": 10**30}, "repetitions"),
    ({"models": [_OLD_MODEL, _priced_at(10**400)]}, "input_cost_per_million"),
    ({"models": [{**_OLD_MODEL, "adapter": "x"}]}, "adapter"),
    (
        {"models": [_OLD_MODEL, _pair("openai", "anthropic_messages")]},
        "wrong provider",
    ),
    ({"request": {"retry": {"retry_on": ["x"]}}}, "retry_on"),
    ({"concurrency": 0}, "concurrency"),
    ({"stop_on": "nope"}, "stop_on"),
    ({"models": [_OLD_MODEL, _priced_at("1")]}, "input_cost_per_million"),
    ({"models": [_OLD_MODEL, _priced_at(-1)]}, "input_cost_per_million"),
    ({"profiles": "nope"}, "nope"),
    (
        {"validation": {"json_object": True}, "validation_fixtures": []},
        "validation_fixtures",
    ),
    (
        {"validation": {"json_object": True}, "validation_fixtures": [_PASSING]},
        "validation_fixtures",
    ),
    ({"validation_fixtures": [_PASSING, _FAILING]}, "validation_fixtures"),
    ({"tools": [{"name": "t", "description": "d"}]}, "tools[0]"),
    ({"prompts": [{**_PROMPT, "validation": {"nope": 1}}]}, "nope"),
    (
        {
            "prompts": [
                {
                    **_PROMPT,
                    "validation": {"json_object": True},
                    "validation_fixtures": [],
                }
            ]
        },
        "validation_fixtures",
    ),
    ({"repetitions": -1}, "repetitions"),
    ({"suite_repetitions": -1}, "suite_repetitions"),
    (
        {"presets": ["json"], "request": {"provider_options": {"openai": "x"}}},
        "openai",
    ),
]


@pytest.mark.parametrize(
    "command",
    [
        ["migrate"],
        ["migrate", "--ci"],
        ["pricing-refresh", "--offline"],
    ],
    ids=" ".join,
)
@pytest.mark.parametrize(("extra", "named"), _REFUSED_ON_LOAD)
def test_a_command_refuses_what_a_run_refuses(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
    extra: dict[str, Any],
    named: str,
) -> None:
    path = _write(tmp_path, {"prompt": "hi", "models": [_OLD_MODEL], **extra})

    run_code, run_error = _exit_and_error([str(path), "--dry-run"], capsys)
    code, error = _exit_and_error([command[0], str(path), *command[1:]], capsys)

    assert run_code == code == 2
    assert named in run_error and named in error


_RETIRED = {"provider": "openai", "model": "gpt-4"}


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (["migrate"], 0),
        (["migrate", "--ci"], 1),
        (["pricing-refresh", "--offline"], 0),
    ],
    ids=["migrate", "migrate --ci", "pricing-refresh"],
)
@pytest.mark.parametrize(
    "extra",
    [
        {"prompts": [{"name": "p", "prompt": "a", "presets": ["nope"]}]},
        {"request": {"provider_options": {"openai": {"n": 2}}}},
        {"models": [_RETIRED, _RETIRED]},
        {"max_requests": 0},
        {"max_estimated_cost_usd": -1},
        {"discovery": [{"provider": "nope"}]},
    ],
    ids=[
        "preset-in-a-prompt",
        "provider-option",
        "repeated-model",
        "max-requests",
        "cost-limit",
        "discovery",
    ],
)
def test_migrate_and_pricing_refresh_leave_the_rest_to_a_run(
    tmp_path: Path,
    command: list[str],
    expected: int,
    extra: dict[str, Any],
) -> None:
    path = _write(tmp_path, {"prompt": "hi", "models": [_RETIRED], **extra})

    try:
        cli(command[0], str(path), *command[1:])
        code: object = 0
    except SystemExit as exc:
        code = exc.code

    assert code == expected


@pytest.mark.parametrize(("flags", "expected"), [([], 0), (["--ci"], 1)])
@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"approvals": []},
        {"prompts": [{"name": "p", "prompt_file": "gone.txt"}]},
        {"prompts": [{"name": "p", "prompt_file": "gone.txt"}], "profiles": "p"},
        {"prompts": [{"name": "p", "prompt": "a"}] * 2},
        {"prompts": [{"prompt": "a"}]},
        {"prompts": [{"name": "strict-json-extraction", "prompt": "a"}]},
        {"prompt": "a", "request": {"input_images": [{"path": "gone.png"}]}},
    ],
    ids=[
        "models-only",
        "approved-file",
        "missing-prompt-file",
        "profile-of-a-prompt-file",
        "repeated-prompt-name",
        "prompt-without-name",
        "prompt-named-like-a-test",
        "missing-image",
    ],
)
def test_migrate_needs_no_prompt_to_give_its_verdict(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: dict[str, Any],
    flags: list[str],
    expected: int,
) -> None:
    path = _write(tmp_path, {"models": [_RETIRED], **extra})
    code: object = 0

    try:
        cli("migrate", str(path), *flags)
    except SystemExit as caught:
        code = caught.code

    assert code == expected
    assert "gpt-4" in capsys.readouterr().out


@pytest.mark.parametrize("key", ["repetitions", "warmups"])
def test_a_wrong_count_is_repeated_in_the_refusal(key):
    with pytest.raises(ValueError) as refusal:
        validate_config_shape({**_base(), key: "3"})

    assert str(refusal.value) == f"'{key}' must be a non-negative integer, got \"3\""


def _beside(key: str) -> dict[str, Any]:
    return {"provider_options": {"all": {"seed": 1}, key: 0.5}}


@pytest.mark.parametrize("key", ["top_p", "openia"])
@pytest.mark.parametrize(
    ("place", "where"),
    [
        (lambda request: {"request": request}, "request"),
        (
            lambda request: {
                "prompts": [{"name": "a", "prompt": "hi", "request": request}]
            },
            "prompts[0].request",
        ),
        (
            lambda request: {"environments": {"ci": {"request": request}}},
            "environments.ci.request",
        ),
    ],
    ids=["request", "prompt", "environment"],
)
def test_a_key_beside_provider_sections_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    place: Any,
    where: str,
    key: str,
) -> None:
    sent = _record_limits(monkeypatch)
    path = _write(tmp_path, {**_base(), **place(_beside(key))})
    message = (
        f"'{where}.provider_options.{key}' is written beside provider sections, "
        "so it would not be sent; move it into 'all' or a provider's section"
    )

    code, error = _exit_and_error([str(path), "--no-save"], capsys)

    assert code == 2
    assert message in error
    assert sent == []
    _assert_gate_refuses(path, capsys, message)


@pytest.mark.parametrize(
    "options",
    [{"all": {"seed": 1}, "_note": "why"}, {"top_p": 0.5, "openia": {}}],
    ids=["note", "no-sections"],
)
def test_notes_and_options_without_sections_still_load(
    tmp_path: Path, options: dict[str, Any]
) -> None:
    config = {**_base(), "request": {"provider_options": options}}

    loaded = load_prepared_config(_write(tmp_path, config))

    assert loaded["request"]["provider_options"] == options


def test_replay_refuses_a_key_beside_provider_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    saved = _saved_run(tmp_path, _two_prompts("low-latency"))
    saved["source_config"]["request"] = _beside("top_p")
    path = tmp_path / "saved.json"
    path.write_text(json.dumps(saved), encoding="utf-8")
    sent = _record_limits(monkeypatch)

    code, error = _exit_and_error(["--replay", str(path), "--no-save"], capsys)

    assert code == 2
    assert "request.provider_options.top_p' is written beside" in error
    assert sent == []


def test_a_rate_exactly_at_its_minimum_loads(tmp_path):
    config = _base()
    smallest = -int(sys.float_info.max)
    config["models"][0]["input_cost_per_million"] = smallest

    loaded = load_config(_write(tmp_path, config))

    assert loaded["models"][0]["input_cost_per_million"] == smallest


@pytest.mark.parametrize(
    "extra",
    [
        {"aliases": {"_why": {"note": "kept for the next switch"}}},
        {"environments": {"_why": {"note": "kept for the next switch"}}},
        {"environments": {"ci": {"aliases": {"_why": {"note": "kept"}}}}},
    ],
    ids=["aliases", "environments", "aliases in an environment"],
)
def test_a_note_object_under_aliases_or_environments_is_not_checked(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    extra: dict[str, Any],
) -> None:
    # CI sets it, and `gate` then exits 1 for want of a record.
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    path = _write(tmp_path, {**_base(), **extra})

    load_prepared_config(path)
    migrate.load_json_object(path)
    with pytest.raises(SystemExit) as caught:
        cli("gate", str(path), "--records", str(tmp_path), "--json")
    assert caught.value.code == 3
    assert "unknown setting" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("extra", "env", "setting"),
    [
        (
            {"aliases": {"_a": {"model": "m", "typo": 1}}, "models": ["_a"]},
            None,
            "aliases._a.typo",
        ),
        ({"environments": {"_e": {"typo": 1}}}, "_e", "environments._e.typo"),
        (
            {
                "aliases": {"_a": {"model": "m", "typo": 1}},
                "environments": {"ci": {"models": ["_a"]}},
            },
            "ci",
            "aliases._a.typo",
        ),
    ],
    ids=["alias", "environment", "alias of the chosen environment"],
)
def test_a_used_underscore_alias_or_environment_is_checked(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: dict[str, Any],
    env: str | None,
    setting: str,
) -> None:
    path = _write(tmp_path, {**_base(), **extra})
    argv = [str(path), "--dry-run", *(["--env", env] if env else [])]

    code, error = _exit_and_error(argv, capsys)

    assert code == 2
    assert f"unknown setting '{setting}'" in error


@pytest.mark.parametrize(
    ("environment", "message"),
    [
        ({"max_requsts": 0}, "unknown setting 'environments._e.max_requsts'"),
        ({"max_requests": "0"}, "'environments._e.max_requests' must be"),
        (5, "'environments._e' must be an object"),
    ],
    ids=["misspelt limit", "limit as text", "not an object"],
)
def test_a_quick_run_checks_the_underscore_environment_it_names(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    environment: object,
    message: str,
) -> None:
    path = _write(tmp_path, {**_base(), "environments": {"_e": environment}})
    quick = ["--quick", "hi", "--models", "mock:m", "--no-env-file"]

    code, error = _exit_and_error(
        [str(path), *quick, "--env", "_e", "--dry-run"], capsys
    )

    assert code == 2
    assert message in error


def test_migrate_checks_a_used_underscore_alias(tmp_path: Path) -> None:
    config = _base()
    config["aliases"] = {"_a": {"model": "m", "typo": 1}}
    config["models"] = ["_a"]

    with pytest.raises(ValueError, match=r"unknown setting 'aliases\._a\.typo'"):
        migrate.load_json_object(_write(tmp_path, config))


def _prompts(*names: str) -> dict[str, Any]:
    config = _base()
    del config["prompt"]
    config["prompts"] = [{"name": name, "prompt": "hi"} for name in names]
    return config


@pytest.mark.parametrize(
    ("config", "environment", "message"),
    [
        (_prompts("a", "a"), None, "custom prompt names must be unique"),
        (
            {
                **_prompts("a"),
                "environments": {"ci": {"prompts": _prompts("b", "b")["prompts"]}},
            },
            "ci",
            "duplicate custom prompt names: b",
        ),
        (
            _prompts("numeric-instruction-check"),
            None,
            (
                "custom prompt names collide with built-in profiles: "
                "numeric-instruction-check"
            ),
        ),
        (
            _prompts("support", "load"),
            None,
            "custom prompt names collide with built-in profiles: load, support",
        ),
    ],
    ids=["file duplicate", "environment duplicate", "built-in name", "alias name"],
)
def test_refused_prompt_names_keep_their_text(
    tmp_path: Path, config: dict[str, Any], environment: str | None, message: str
) -> None:
    with pytest.raises(ValueError) as caught:
        load_prepared_config(_write(tmp_path, config), environment)
    assert str(caught.value) == message


@pytest.mark.parametrize(
    ("extra", "key"),
    [
        (
            '"max_estimated_cost_usd":0,"max_estimated_cost_usd":100',
            "max_estimated_cost_usd",
        ),
        ('"request":{"max_tokens":5,"max_tokens":900}', "max_tokens"),
    ],
)
def test_duplicate_json_settings_are_refused_before_planning(
    tmp_path, capsys, extra, key
):
    path = _write(tmp_path, _base())
    path.write_text("{" + extra + "," + path.read_text()[1:])
    code, error = _exit_and_error([str(path), "--dry-run"], capsys)
    assert code == 2
    assert "duplicate" in error and key in error
    _assert_gate_refuses(path, capsys, "duplicate")
    with pytest.raises(ValueError, match="duplicate"):
        migrate.load_json_object(path)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_temperature_is_refused(tmp_path, value):
    path = _write(tmp_path, {**_base(), "request": {"temperature": value}})
    with pytest.raises(ValueError, match=r"request\.temperature"):
        load_config(path)


@pytest.mark.parametrize("flags", [("--tests", "p"), ("--prompt", "p"), ()])
@pytest.mark.parametrize("parent", [{}, {"max_output_tokens": 1024}])
def test_custom_prompt_limit_replaces_run_and_default(
    tmp_path, monkeypatch, flags, parent
):
    config = _base()
    del config["prompt"]
    if parent:
        config["request"] = parent
    if not flags:
        config["profiles"] = ["p"]
    config["prompts"] = [{"name": "p", "prompt": "ok", "request": {"max_tokens": 8}}]
    sent = _record_limits(monkeypatch)
    mock_run(str(_write(tmp_path, config)), *flags, "--no-save")
    assert sent == [8]


def test_replay_preserves_prompt_limit_across_both_formats(tmp_path, monkeypatch):
    config = {**_two_prompts("json"), "request": {"max_output_tokens": 400}}
    saved = _saved_run(tmp_path, config)
    sent = _record_limits(monkeypatch)
    path = tmp_path / "saved.json"
    for old in (False, True):
        if old:
            saved["settings"].pop("prompt_limit_precedence", None)
        path.write_text(json.dumps(saved))
        mock_run(
            "--replay",
            str(path),
            "--tests",
            "own,filled",
            "--no-save",
            "--trust-result-routes",
        )
    assert sent == [900, 400, 400, 400]
