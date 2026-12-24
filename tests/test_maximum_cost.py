"""The maximum cost shown before a run must hold."""

import json
from pathlib import Path

import pytest

from llm_preflight import cli, mcp
from llm_preflight.catalog import resolve_models
from llm_preflight.client import PROVIDER_DEFAULTS, create_client
from llm_preflight.features import check_budget, estimate_budget
from llm_preflight.runner import load_config

# One dollar per input or output token, so a cost reads as a token count.
PER_TOKEN = 1_000_000


def _config(request, prompt="hello", *, output_rate=PER_TOKEN, **model):
    return {
        "prompt": prompt,
        "repetitions": 1,
        "warmups": 0,
        "max_estimated_cost_usd": 1_000_000,
        "request": {"retry": {"max_attempts": 1}, **request},
        "models": [
            {
                "provider": "openai_compatible",
                "model": "priced-model",
                "base_url": "https://llm.example.test/v1",
                "input_cost_per_million": PER_TOKEN,
                "output_cost_per_million": output_rate,
                **model,
            }
        ],
    }


def _assert_cost_unknown(config):
    budget = estimate_budget(config)
    assert budget["estimated_cost_usd"] is None
    assert budget["maximum_estimated_cost_usd"] is None
    with pytest.raises(ValueError, match="cannot enforce max_estimated_cost_usd"):
        check_budget(config)


@pytest.mark.parametrize(
    "request_options",
    [
        {"max_output_tokens": None},
        {"max_output_tokens": None, "max_tokens": 100},
        {"max_tokens": None},
        {"max_output_tokens": 0},
        {"max_output_tokens": -1},
        {"max_output_tokens": 1.5},
        {"max_output_tokens": "100"},
        {"max_output_tokens": True},
    ],
)
def test_missing_limit_makes_cost_unknown(request_options):
    _assert_cost_unknown(_config(request_options))


def _sent_limit(body):
    if "generationConfig" in body:
        return body["generationConfig"]["maxOutputTokens"]
    keys = {"max_tokens", "max_completion_tokens", "max_output_tokens"} & body.keys()
    assert len(keys) == 1
    return body[keys.pop()]


# `mock` sends nothing and `typesafe` has no text request.
ROUTES = [
    {"provider": name}
    for name in sorted(PROVIDER_DEFAULTS)
    if name not in {"mock", "typesafe"}
] + [{"provider": "openai", "adapter": "openai_responses"}]

# Providers whose route must be one of their own hosts.
BASE_URLS = {
    "bedrock": "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1",
    "foundry": "https://resource.services.ai.azure.com/openai/v1",
}


@pytest.mark.parametrize("route", ROUTES, ids=lambda route: "-".join(route.values()))
@pytest.mark.parametrize(
    "request_options,sent",
    [
        ({}, 256),
        ({"max_tokens": 66}, 66),
        ({"max_output_tokens": 77, "max_tokens": 66}, 77),
        ({"max_output_tokens": None}, None),
    ],
)
def test_estimate_and_request_use_one_limit(route, request_options, sent):
    model = {**PROVIDER_DEFAULTS[route["provider"]], **route, "model": "some-model"}
    model["base_url"] = BASE_URLS.get(
        route["provider"], model.get("base_url", "https://llm.example.test/v1")
    )
    config = _config(request_options, output_rate=PER_TOKEN, **model)
    # Input is free here, so the maximum is the output limit alone.
    config["models"][0]["input_cost_per_million"] = 0

    body = create_client(model, 10).body("hello", config["request"])

    assert _sent_limit(body) == sent
    assert estimate_budget(config)["maximum_estimated_cost_usd"] == (
        None if sent is None else pytest.approx(sent)
    )


@pytest.mark.parametrize(
    "prompt,system_prompt",
    [
        ("Привет, как у тебя дела сегодня вечером?", "Отвечай коротко."),
        ('{"a":[1,2,3],"b":{}}', ""),
        ("日本語の文章です", "🙂🙂🙂"),
        ("", ""),
        ("plain English words " * 50, [{"type": "text", "text": "Будь краток."}]),
        ("broken \ud800 surrogate", ""),
    ],
)
def test_maximum_counts_every_byte(prompt, system_prompt):
    config = _config(
        {"max_output_tokens": 1, "system_prompt": system_prompt},
        prompt,
        output_rate=0,
    )
    texts = [prompt]
    if isinstance(system_prompt, str):
        texts.append(system_prompt)
    else:
        texts.append("Будь краток.")
    size = sum(len(text.encode("utf-8", "surrogatepass")) for text in texts)

    maximum = estimate_budget(config)["maximum_estimated_cost_usd"]

    # At least one token per byte, plus room for what a provider adds.
    assert maximum >= size + 16


def test_maximum_adds_a_fixed_amount_and_keeps_the_normal_estimate():
    config = _config(
        {"max_output_tokens": 1, "retry": {"max_attempts": 3}},
        "Привет, мир!" * 4,
        output_rate=0,
    )

    budget = estimate_budget(config)

    assert budget["estimated_cost_usd"] == pytest.approx(12)  # 48 characters / 4
    assert budget["maximum_estimated_cost_usd"] == pytest.approx((84 + 32) * 3)


@pytest.mark.parametrize(
    "model,provider_options",
    [
        ({"provider": "gemini"}, {"cachedContent": "cachedContents/abc"}),
        ({"provider": "gemini"}, {"cached_content": "cachedContents/abc"}),
        ({"provider": "gemini"}, {"gemini": {"cachedContent": "cachedContents/a"}}),
        ({"adapter": "openai_responses"}, {"previous_response_id": "resp_1"}),
        ({"adapter": "openai_responses"}, {"conversation": "conv_1"}),
        ({"adapter": "openai_responses"}, {"openai": {"conversation": "conv_1"}}),
        ({}, {"all": {"previous_response_id": "resp_1"}}),
    ],
)
def test_uncounted_options_make_cost_unknown(model, provider_options):
    _assert_cost_unknown(
        _config(
            {"max_output_tokens": 10, "provider_options": provider_options}, **model
        )
    )


# Examples with no bundled price, whose cost is therefore unknown.
UNPRICED_EXAMPLES = {"cohere-command-a-plus", "foundry-mai-thinking-1"}


@pytest.mark.parametrize(
    "path",
    [
        path
        for path in sorted(Path("examples").glob("*.json"))
        if "max_estimated_cost_usd" in path.read_text(encoding="utf-8")
    ],
    ids=lambda path: path.stem,
)
def test_example_configs_pass_their_own_limits(path, snapshot_review_day):
    config = load_config(path)
    budget = estimate_budget(config, resolve_models(config))
    cost = budget["maximum_estimated_cost_usd"]

    if path.stem in UNPRICED_EXAMPLES:
        assert cost is None
    else:
        assert cost is not None
        assert cost <= config["max_estimated_cost_usd"]


def _write_null_limit_config(tmp_path):
    config = _config({"max_output_tokens": None})
    (tmp_path / "benchmark.json").write_text(json.dumps(config), encoding="utf-8")


def test_cli_refuses_a_null_limit_under_a_cost_limit(tmp_path, monkeypatch, capsys):
    _write_null_limit_config(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv", ["llm-preflight", "benchmark.json", "--dry-run", "--no-env-file"]
    )

    with pytest.raises(SystemExit) as exit_:
        cli.main()

    assert exit_.value.code == 2
    assert "cannot enforce max_estimated_cost_usd" in capsys.readouterr().err


def test_mcp_dry_run_reports_a_null_limit_under_a_cost_limit(tmp_path):
    _write_null_limit_config(tmp_path)
    params = {"name": "dry_run_plan", "arguments": {"config": "benchmark.json"}}

    response = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        tmp_path,
    )

    plan = response["result"]["structuredContent"]
    assert plan["maximum_estimated_cost_usd"] is None
    assert plan["budget_limits"]["violations"] == [
        "pricing is unknown; cannot enforce max_estimated_cost_usd"
    ]


def test_plan_does_not_put_the_maximum_down_to_retries(tmp_path, monkeypatch, capsys):
    config = _config({"max_output_tokens": 1})
    (tmp_path / "benchmark.json").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv", ["llm-preflight", "benchmark.json", "--dry-run", "--no-env-file"]
    )

    cli.main()

    (line,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("Cost:")]
    assert line == "Cost: $2.000000 nominal; up to $38.000000"
