"""Request refusals that are read from the models data."""

import base64
import json
import sys
from datetime import date, datetime, timezone

import pytest

from llm_preflight import (
    argument_rules,
    call_sites,
    cli,
    clock,
    mcp,
    model_data,
    retirements,
)
from llm_preflight.client import (
    claude_behaviour,
    create_client,
    supports_temperature,
    validate_native_request_options,
)
from llm_preflight.providers import PROVIDER_DEFAULTS
from llm_preflight.scan.calls import python_calls

CLAUDE_MODELS = sorted(
    model
    for provider, model in model_data.BUNDLED_BEHAVIOURS
    if provider == "anthropic"
)
_ENABLED = {"type": "enabled", "budget_tokens": 2048}
# Each is one request setting, written the same way in a config and in SDK code.
PROBES = [
    {"temperature": 1},
    {"temperature": 0.5},
    {"top_p": 0.99},
    {"top_p": 0.9},
    {"top_k": 5},
    {"temperature": 1, "top_p": 0.99},
    {"thinking": {"type": "adaptive"}},
    {"thinking": {"type": "disabled"}},
    {"thinking": {"type": "between_tools"}},
    {"thinking": _ENABLED},
    {"thinking": {"type": "enabled", "budget_tokens": 100}},
    {"thinking": {"type": "enabled"}},
    {"thinking": {"type": "disabled"}, "output_config": {"effort": "max"}},
    {"thinking": {"type": "between_tools"}, "output_config": {"effort": "xhigh"}},
    {"tool_choice": {"type": "auto"}},
    {"tool_choice": {"type": "any"}},
    {"thinking": _ENABLED, "tool_choice": {"type": "tool", "name": "a"}},
]


def _today():
    return datetime.now(timezone.utc).date()


def _claude(model, **extra):
    return {"provider": "anthropic", "model": model, **extra}


def _refused(model, settings):
    options = {
        "max_output_tokens": 4096,
        "provider_options": {"anthropic": settings},
    }
    try:
        validate_native_request_options(_claude(model), options)
    except ValueError:
        return True
    return False


def _call_breaks(model, settings):
    arguments = "".join(f", {key}={value!r}" for key, value in settings.items())
    source = (
        "import anthropic\n"
        "client = anthropic.Anthropic()\n"
        f"client.messages.create(model={model!r}, max_tokens=4096, "
        f"messages=[]{arguments})\n"
    )
    (call,) = python_calls(source)
    row, layer = call_sites._row("anthropic", model, _today())
    findings, _ = argument_rules.rule_findings(call, row, layer)
    return any(item["effect"] == "breaks" for item in findings)


@pytest.mark.parametrize(
    "model", [*CLAUDE_MODELS, "claude-opus-4-5", "claude-haiku-4-5"]
)
def test_client_and_call_check_use_the_same_rows(model):
    row, _ = call_sites._row("anthropic", model, _today())

    assert claude_behaviour(model) is row
    assert [_refused(model, probe) for probe in PROBES] == [
        _call_breaks(model, probe) for probe in PROBES
    ]


@pytest.mark.parametrize("alias", ["claude-opus-4-5", "claude-haiku-4-5"])
def test_user_retirement_row_keeps_the_alias_refusals(alias, tmp_path):
    row = {
        "status": "active",
        "as_of": "2026-01-01",
        "source_url": "https://example.com/models",
    }
    path = tmp_path / "models.json"
    path.write_text(
        json.dumps({"schema_version": 1, "retirements": {"anthropic": {alias: row}}}),
        encoding="utf-8",
    )
    expected = [_refused(alias, probe) for probe in PROBES]
    assert any(expected)

    with model_data.applied(model_data.load_overlay(path, "models.json")):
        assert [_refused(alias, probe) for probe in PROBES] == expected


@pytest.mark.parametrize("model", CLAUDE_MODELS)
def test_temperature_is_sent_only_where_the_row_accepts_every_value(model):
    accepts = model_data.BUNDLED_BEHAVIOURS["anthropic", model]["sampling_parameters"][
        "accepts"
    ]

    assert supports_temperature(_claude(model)) is (accepts is True)


@pytest.mark.parametrize("model", CLAUDE_MODELS)
@pytest.mark.parametrize("settings", [{"temperature": 1}, {"top_p": 0.99}])
def test_default_sampling_value_alone_is_sent(model, settings):
    options = {"provider_options": {"anthropic": settings}}
    body = create_client(_claude(model), 10).body("hi", options)

    assert settings.items() <= body.items()


@pytest.mark.parametrize("budget", [4096, 9000])
def test_thinking_budget_not_below_the_reply_limit_is_refused(budget):
    # The request sends no beta header that would allow it.
    thinking = {"type": "enabled", "budget_tokens": budget}

    assert _refused("claude-haiku-4-5-20251001", {"thinking": thinking})


@pytest.mark.parametrize("budget", [None, 100, 9000])
def test_budget_refusal_names_the_setting_and_its_bounds(budget):
    thinking = {"type": "enabled"}
    if budget is not None:
        thinking["budget_tokens"] = budget
    bounds = r"thinking\.budget_tokens: it takes 1024 or more, below max_output_tokens"

    with pytest.raises(ValueError, match=bounds):
        validate_native_request_options(
            _claude("claude-haiku-4-5-20251001"),
            {
                "max_output_tokens": 4096,
                "provider_options": {"anthropic": {"thinking": thinking}},
            },
        )


@pytest.mark.parametrize("settings", [{"thinking": {}}, {"tool_choice": {}}])
def test_setting_without_its_type_is_refused(settings):
    assert _refused("claude-sonnet-5-6", settings)


@pytest.mark.parametrize(
    "settings", [{"temperature": 1}, {"top_p": 0.99}, {"top_k": 5}]
)
@pytest.mark.parametrize("model", ["claude-haiku-4-5-20251001", "claude-unlisted-1"])
def test_api_version_without_sampling_parameters_refuses_them(model, settings):
    config = _claude(model, api_version="2026-10-21")

    assert supports_temperature(config) is False
    with pytest.raises(ValueError, match=next(iter(settings))):
        validate_native_request_options(
            config, {"provider_options": {"anthropic": settings}}
        )


def test_request_temperature_the_row_refuses_names_that_setting():
    config = _claude("claude-opus-5-6", supports_temperature=True)

    with pytest.raises(ValueError, match="temperature: it takes 1"):
        validate_native_request_options(config, {"temperature": 0.2})


@pytest.mark.parametrize(
    "model,settings,refused",
    [
        ({"provider": "openai", "model": "gpt-5.6-sol"}, {"temperature": 1}, None),
        (
            {"provider": "openai", "model": "gpt-5.6-sol"},
            {"provider_options": {"service_tier": "priority"}},
            "GPT-5.6",
        ),
        (
            {"provider": "openai", "model": "gpt-6.2-astra"},
            {"provider_options": {"service_tier": "priority"}},
            "GPT-6",
        ),
        (
            {"provider": "minimax", "model": "MiniMax-M4"},
            {"provider_options": {"thinking": {"type": "disabled"}}},
            "thinking type",
        ),
        (
            {"provider": "zai", "model": "glm-5.3-flash"},
            {"provider_options": {"thinking": {"type": "disabled"}}},
            "enabled reasoning",
        ),
        (
            {"provider": "mistral", "model": "mistral-large-4"},
            {"temperature": 0},
            "top_p",
        ),
        (
            {"provider": "qwen", "model": "qwen4-max", "max_tokens_parameter": "x"},
            {},
            "max_completion_tokens",
        ),
    ],
)
def test_same_verdict_from_data(model, settings, refused):
    if refused is None:
        assert supports_temperature(model) is False
        return
    with pytest.raises(ValueError, match=refused):
        validate_native_request_options(model, settings)


def test_request_lists_are_bundled_data_a_user_file_cannot_set(
    tmp_path, snapshot_review_day
):
    text = model_data.bundled_text()
    model_data.parse_document(text, today=snapshot_review_day)
    path = tmp_path / "models.json"
    path.write_text(
        json.dumps({"schema_version": 1, "request_lists": {}}), encoding="utf-8"
    )

    with pytest.raises(ValueError, match="request_lists"):
        model_data.load_overlay(path, "models.json")


def _cli(monkeypatch, *arguments):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *map(str, arguments)])
    try:
        return cli.main()
    except SystemExit as stop:
        return stop.code


_ROUTES = [
    *({"provider": name, "model": "m"} for name in PROVIDER_DEFAULTS),
    {"provider": "openai_compatible", "model": "m"},
    {"provider": "openai", "model": "gpt-5.5", "adapter": "openai_responses"},
    {"provider": "xai", "model": "m", "adapter": "openai_responses"},
    _claude("claude-sonnet-4-6"),
]


@pytest.mark.parametrize("model", _ROUTES)
@pytest.mark.parametrize("field", ["stream", "stream_options"])
def test_stream_options_are_refused_on_every_route(model, field):
    options = {"provider_options": {field: False}}

    with pytest.raises(ValueError, match=field):
        validate_native_request_options(model, options)


def _config(tmp_path, model, provider_options):
    path = tmp_path / "bench.json"
    path.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [_claude(model)],
                "max_requests": 9,
                "max_estimated_cost_usd": 1,
                "request": {
                    "max_output_tokens": 4096,
                    "provider_options": provider_options,
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def test_stream_option_stops_a_dry_run_with_exit_2(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = _config(tmp_path, "claude-sonnet-4-6", {"stream": False})

    assert _cli(monkeypatch, path, "--dry-run") == 2
    assert "stream" in capsys.readouterr().err


@pytest.fixture
def replacement_review_day(monkeypatch):
    """`migrate` names a replacement only until its retirement row goes stale."""
    reviewed = min(
        date.fromisoformat(retirements.PUBLIC_RETIREMENTS["anthropic", model]["as_of"])
        for model in ("claude-opus-4-5-20251101", "claude-sonnet-4-5-20250929")
    )
    monkeypatch.setattr(clock, "today_utc", lambda: reviewed)


@pytest.mark.parametrize(
    "provider_options,setting",
    [
        ({"anthropic": {"thinking": _ENABLED}}, "thinking.type"),
        ({"all": {"top_p": 0.9}}, "top_p: it takes 0.99"),
        ({"top_k": 5}, "top_k: it takes no value"),
    ],
)
def test_refusal_names_model_replacement_and_setting(
    tmp_path, monkeypatch, capsys, replacement_review_day, provider_options, setting
):
    monkeypatch.chdir(tmp_path)
    path = _config(tmp_path, "claude-opus-4-5-20251101", provider_options)

    code = _cli(monkeypatch, "migrate", path, "--output", tmp_path / "new.json")

    error = capsys.readouterr().err
    assert code == 2
    assert "claude-opus-4-5-20251101" in error
    assert "claude-opus-5-6" in error
    assert setting in error
    assert not (tmp_path / "new.json").exists()


def test_refusal_names_every_swap_of_the_plan(
    tmp_path, monkeypatch, capsys, replacement_review_day
):
    monkeypatch.chdir(tmp_path)
    path = _config(tmp_path, "claude-opus-4-5-20251101", {"top_k": 5})
    config = json.loads(path.read_text(encoding="utf-8"))
    config["models"].append(_claude("claude-sonnet-4-5-20250929"))
    path.write_text(json.dumps(config), encoding="utf-8")

    code = _cli(monkeypatch, "migrate", path, "--output", tmp_path / "new.json")

    error = capsys.readouterr().err
    assert code == 2
    assert (
        "replacing claude-opus-4-5-20251101 with claude-opus-5-6, "
        "claude-sonnet-4-5-20250929 with claude-sonnet-5-6: " in error
    )


def _thinking(config):
    return {"generationConfig": {"thinkingConfig": config}}


_ARGON = ("gemini", "gemini-4-argon")
_GLM = ("zai", "glm-5.3")
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    "AAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
_POSITIVE_LIMIT = "Gemini 4 needs request.max_output_tokens to be a positive whole"


@pytest.mark.parametrize(
    "route,request_settings,message",
    [
        (
            _ARGON,
            {"provider_options": _thinking({"thinkingLevel": "MINIMAL"})},
            "Gemini 4 thinkingLevel must be LOW, MEDIUM, HIGH",
        ),
        (
            _ARGON,
            {"provider_options": _thinking("LOW")},
            "Gemini 4 thinkingConfig must be an object",
        ),
        (
            _ARGON,
            {"max_output_tokens": 100_000},
            "Gemini 4 synchronous output is limited to 65536 tokens",
        ),
        (_ARGON, {"max_output_tokens": 0}, _POSITIVE_LIMIT),
        (
            _ARGON,
            {"provider_options": {"cachedContent": "cachedContents/x"}},
            "Gemini 4 supports implicit caching only",
        ),
        (
            _GLM,
            {"provider_options": {"reasoning_effort": "medium"}},
            "GLM-5.3 reasoning effort must be low, high, or max",
        ),
        (
            _GLM,
            {"input_images": [{"path": "shot.png", "mime_type": "image/png"}]},
            "GLM-5.3 is text-only; remove input_images",
        ),
    ],
)
def test_client_refusal_is_reported_before_a_run(
    tmp_path, monkeypatch, capsys, route, request_settings, message
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "shot.png").write_bytes(_PNG)
    provider, model = route
    path = tmp_path / "bench.json"
    path.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [{"provider": provider, "model": model}],
                "max_requests": 99,
                "request": request_settings,
            }
        ),
        encoding="utf-8",
    )

    def unexpected_transport(*args, **kwargs):
        pytest.fail("a refused request must not be sent")

    monkeypatch.setattr("llm_preflight.transport.open_public_url", unexpected_transport)

    for arguments in (["--dry-run"], []):
        assert _cli(monkeypatch, path, *arguments) == 2
        assert message in capsys.readouterr().err
    assert _cli(monkeypatch, path, "--doctor") == 1
    assert message in capsys.readouterr().out
    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "validate_config", "arguments": {"config": path.name}},
        },
        tmp_path,
    )
    report = response["result"]["structuredContent"]
    assert report["ok"] is False
    assert message in json.dumps(report["checks"])


@pytest.mark.parametrize(
    "request_settings,message",
    [
        (
            {"provider_options": _thinking({"thinkingLevel": "MINIMAL"})},
            "Gemini 4 thinkingLevel must be LOW, MEDIUM, HIGH",
        ),
        (
            {"max_output_tokens": 100_000},
            "Gemini 4 synchronous output is limited to 65536 tokens",
        ),
    ],
)
@pytest.mark.parametrize("command", ["migrate", "retirement-pr"])
def test_gemini_4_replacement_refusal_writes_nothing(
    tmp_path, monkeypatch, capsys, command, request_settings, message
):
    monkeypatch.chdir(tmp_path)
    reviewed = date.fromisoformat(retirements.PUBLIC_RETIREMENTS[_ARGON]["as_of"])
    monkeypatch.setattr(clock, "today_utc", lambda: reviewed)
    path = tmp_path / "bench.json"
    path.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [{"provider": _ARGON[0], "model": _ARGON[1]}],
                "request": request_settings,
            }
        ),
        encoding="utf-8",
    )
    before = path.read_text(encoding="utf-8")
    arguments = {
        "migrate": ["migrate", path, "--output", tmp_path / "new.json"],
        "retirement-pr": [
            "retirement-pr",
            "--source",
            tmp_path,
            "--config",
            path,
            "--body",
            tmp_path / "body.md",
        ],
    }[command]

    assert _cli(monkeypatch, *arguments) == 2

    error = capsys.readouterr().err
    assert f"replacing gemini-4-argon with gemini-4-carbon: {message}" in error
    assert [entry.name for entry in tmp_path.iterdir()] == ["bench.json"]
    assert path.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("flags", [[], ["--run"]])
def test_gemini_4_candidate_already_on_disk_is_refused(
    tmp_path, monkeypatch, capsys, flags
):
    monkeypatch.chdir(tmp_path)
    reviewed = date.fromisoformat(retirements.PUBLIC_RETIREMENTS[_ARGON]["as_of"])
    monkeypatch.setattr(clock, "today_utc", lambda: reviewed)
    path = tmp_path / "bench.json"
    path.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [{"provider": _ARGON[0], "model": _ARGON[1]}],
                "request": {
                    "provider_options": _thinking({"thinkingLevel": "HIGH"}),
                },
            }
        ),
        encoding="utf-8",
    )
    assert _cli(monkeypatch, "migrate", path, "--output", "new.json") in (0, None)
    # A candidate that an earlier version wrote with a level Gemini 4 refuses.
    for file in (path, tmp_path / "new.json"):
        text = file.read_text(encoding="utf-8")
        file.write_text(text.replace("HIGH", "MINIMAL"), encoding="utf-8")
    capsys.readouterr()
    receipt = ["--verify-approval-receipt", "receipt.json"]

    code = _cli(monkeypatch, "migrate", path, "--output", "new.json", *flags, *receipt)

    assert code == 2
    assert "Gemini 4 thinkingLevel must be" in capsys.readouterr().err


@pytest.mark.parametrize(
    "route,request_settings",
    [
        (_ARGON, {"max_output_tokens": 100_000}),
        (_GLM, {"provider_options": {"reasoning_effort": "medium"}}),
    ],
)
def test_responses_adapter_keeps_its_own_rules(
    tmp_path, monkeypatch, route, request_settings
):
    monkeypatch.chdir(tmp_path)
    provider, model = route
    path = tmp_path / "bench.json"
    path.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [
                    {
                        "provider": provider,
                        "model": model,
                        "adapter": "openai_responses",
                        # Gemini's own host has no Responses endpoint.
                        "base_url": "https://gateway.example.com/v1",
                    }
                ],
                "request": request_settings,
            }
        ),
        encoding="utf-8",
    )

    assert _cli(monkeypatch, path, "--dry-run") in (0, None)


_TAKES_IMAGES = {"provider": "openai", "model": "gpt-5.5"}


@pytest.mark.parametrize(
    "route,message",
    [
        (
            {
                "provider": "openai",
                "model": "gpt-5.5",
                "name": "responses",
                "adapter": "openai_responses",
            },
            "the OpenAI Responses adapter does not support input_images",
        ),
        (
            {"provider": "anthropic", "model": "claude-sonnet-5-6"},
            "the Anthropic adapter does not support input_images",
        ),
    ],
)
def test_text_only_adapter_is_refused_before_an_earlier_model_is_sent(
    tmp_path, monkeypatch, capsys, route, message
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "shot.png").write_bytes(_PNG)
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(key, "test-key")
    path = tmp_path / "bench.json"
    path.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [_TAKES_IMAGES, route],
                "max_requests": 99,
                "request": {
                    "input_images": [{"path": "shot.png", "mime_type": "image/png"}]
                },
            }
        ),
        encoding="utf-8",
    )
    sent = []

    def unexpected_transport(*args, **kwargs):
        sent.append(args)
        raise OSError("a refused run must not send")

    monkeypatch.setattr("llm_preflight.transport.open_public_url", unexpected_transport)

    for arguments in (["--dry-run"], []):
        assert _cli(monkeypatch, path, *arguments) == 2
        assert message in capsys.readouterr().err
    assert _cli(monkeypatch, path, "--doctor") == 1
    assert message in capsys.readouterr().out

    def tool(name, **arguments):
        return mcp._response(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": name,
                    "arguments": {"config": path.name, **arguments},
                },
            },
            tmp_path,
        )["result"]

    report = tool("validate_config")["structuredContent"]
    assert report["ok"] is False
    assert message in json.dumps(report["checks"])
    for result in (
        tool("dry_run_plan"),
        tool("run_preflight", confirm_paid_run=True),
    ):
        assert result["isError"] is True
        assert message in json.dumps(result)
    assert sent == []
