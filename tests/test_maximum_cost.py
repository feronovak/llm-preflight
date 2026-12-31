"""The maximum cost shown before a run must hold."""

import json
import random
import unicodedata
from datetime import date
from pathlib import Path

import pytest

from llm_preflight import cli, mcp, pricing, reporting
from llm_preflight.catalog import discover_models, resolve_models
from llm_preflight.client import (
    PROVIDER_DEFAULTS,
    MockClient,
    create_client,
    longer_cache_settings,
    validate_native_request_options,
)
from llm_preflight.config import load_config
from llm_preflight.plan import (
    check_budget,
    dry_run_plan,
    estimate_budget,
    estimate_prompt_tokens,
)
from llm_preflight.pricing import (
    apply_live_catalog_pricing,
    estimate_sample_cost,
    resolve_pricing,
    tier_ends,
)

# One dollar per input or output token, so a cost reads as a token count.
PER_TOKEN = 1_000_000

# The one xAI model that does not reason, so its cost has a maximum.
XAI_MODEL = "grok-4.20-0309-non-reasoning"


def _model_for(provider, other):
    return {"model": XAI_MODEL if provider == "xai" else other}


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
    model = {
        **PROVIDER_DEFAULTS[route["provider"]],
        **route,
        **_model_for(route["provider"], "some-model"),
    }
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
        (
            "Привет, как \N{CYRILLIC SMALL LETTER U} тебя дела сегодня вечером?",
            "Отвечай коротко.",
        ),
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


def _write_zero_limit_config(tmp_path, limit=0):
    config = _config({"max_output_tokens": limit})
    (tmp_path / "benchmark.json").write_text(json.dumps(config), encoding="utf-8")


def test_cli_refuses_a_zero_limit_under_a_cost_limit(tmp_path, monkeypatch, capsys):
    _write_zero_limit_config(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv", ["llm-preflight", "benchmark.json", "--dry-run", "--no-env-file"]
    )

    with pytest.raises(SystemExit) as exit_:
        cli.main()

    assert exit_.value.code == 2
    assert "cannot enforce max_estimated_cost_usd" in capsys.readouterr().err


@pytest.mark.parametrize("limit", [0, 2**53 + 1], ids=["zero", "past-2^53"])
def test_mcp_dry_run_names_an_unpriceable_limit_under_a_cost_limit(tmp_path, limit):
    _write_zero_limit_config(tmp_path, limit)
    params = {"name": "dry_run_plan", "arguments": {"config": "benchmark.json"}}

    response = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        tmp_path,
    )

    plan = response["result"]["structuredContent"]
    assert plan["maximum_estimated_cost_usd"] is None
    assert plan["budget_limits"]["violations"] == [
        (
            "the cost is unknown because of request.max_output_tokens; "
            "cannot enforce max_estimated_cost_usd"
        )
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


def _recorded_input():
    """Each provider's largest mean input a request in the recorded runs."""
    largest = {}
    for path in sorted(Path("docs/data").glob("model-comparison-*.json")):
        for row in json.loads(path.read_text(encoding="utf-8"))["rows"]:
            if row["api_successful"] and row["input_tokens"]:
                mean = row["input_tokens"] / row["api_successful"]
                provider = row["provider"]
                largest[provider] = max(mean, largest.get(provider, 0))
    return largest


def _case_text_tokens():
    """Expected input a request for the text of the recorded runs' cases."""
    config = load_config(Path("examples/current-model-comparison.json"))
    config["models"] = _config({})["models"]
    config["models"][0]["output_cost_per_million"] = 0
    config["request"] = {"max_output_tokens": 1}
    budget = estimate_budget(config)
    return budget["estimated_cost_usd"] / budget["requests"]


@pytest.mark.parametrize("provider", sorted(_recorded_input()))
def test_maximum_covers_recorded_provider_input(provider):
    added = _recorded_input()[provider] - _case_text_tokens()
    config = _config(
        {"max_output_tokens": 1},
        "",
        output_rate=0,
        provider=provider,
        base_url=PROVIDER_DEFAULTS[provider]["base_url"],
        **_model_for(provider, "priced-model"),
    )

    allowance = estimate_budget(config)["maximum_estimated_cost_usd"]

    # With no text, the maximum is the allowance. Half again is the margin.
    assert allowance >= 1.5 * added


def _maximum(request_options, **model):
    config = _config(
        {"max_output_tokens": 1, **request_options}, output_rate=0, **model
    )
    return estimate_budget(config)["maximum_estimated_cost_usd"]


SCHEMA = {
    "type": "object",
    "properties": {"ответ": {"description": "\N{CYRILLIC SMALL LETTER HA}" * 5000}},
}


@pytest.mark.parametrize(
    "model,provider_options",
    [
        ({}, {"tools": [{"type": "function", "function": {"parameters": SCHEMA}}]}),
        ({}, {"functions": [{"name": "f", "parameters": SCHEMA}]}),
        ({}, {"response_format": {"json_schema": {"schema": SCHEMA}}}),
        ({"adapter": "openai_responses"}, {"text": {"format": {"schema": SCHEMA}}}),
        ({"provider": "anthropic"}, {"tools": [{"name": "f", "input_schema": SCHEMA}]}),
        ({"provider": "anthropic"}, {"output_config": {"schema": SCHEMA}}),
        ({"provider": "gemini"}, {"generationConfig": {"responseSchema": SCHEMA}}),
        ({"provider": "gemini"}, {"tools": [{"functionDeclarations": [SCHEMA]}]}),
    ],
)
def test_maximum_counts_tool_definitions_and_schemas(model, provider_options):
    added = _maximum({"provider_options": provider_options}, **model) - _maximum(
        {}, **model
    )

    size = len(json.dumps(SCHEMA, ensure_ascii=False).replace(" ", "").encode())
    assert added >= size


@pytest.mark.parametrize(
    "model,provider_options",
    [
        ({"provider": "gemini"}, {"tools": [{"google_search": {}}]}),
        ({"provider": "gemini"}, {"tools": [{"urlContext": {}}]}),
        (
            {"provider": "gemini"},
            {"tools": [{"functionDeclarations": [], "codeExecution": {}}]},
        ),
        ({"provider": "anthropic"}, {"tools": [{"type": "web_search_20260209"}]}),
        ({"provider": "anthropic"}, {"mcp_servers": [{"url": "https://m.test"}]}),
        ({"adapter": "openai_responses"}, {"tools": [{"type": "file_search"}]}),
        ({}, {"tools": [{"type": "builtin_function"}]}),
        ({}, {"tools": "web_search"}),
        ({}, {"web_search_options": {}}),
        ({}, {"search_parameters": {"mode": "auto"}}),
        ({}, {"enable_search": True}),
        (
            {"provider": "qwen", "model": "qwen4-max"},
            {"qwen": {"enable_code_interpreter": True}},
        ),
        ({}, {"data_sources": [{"type": "azure_search"}]}),
        ({"provider": "openrouter"}, {"plugins": [{"id": "web"}]}),
        ({"provider": "openrouter", "model": "vendor/model:online"}, {}),
    ],
)
def test_hosted_search_makes_cost_unknown(model, provider_options):
    _assert_cost_unknown(
        _config(
            {"max_output_tokens": 10, "provider_options": provider_options}, **model
        )
    )


# The ways a route reaches OpenRouter.
OPENROUTER_ROUTES = [
    {"provider": "openrouter"},
    {"base_url": "https://openrouter.ai/api/v1"},
    {"base_url": "https://eu.OpenRouter.ai./api/v1"},
]


@pytest.mark.parametrize("route", OPENROUTER_ROUTES)
@pytest.mark.parametrize(
    "model_id",
    [
        "vendor/model:online",
        "vendor/model:nitro",
        "vendor/model:free:nitro",
        "vendor/model:nitro:free",
        "vendor/model:NITRO",
        "vendor/model:Online",
    ],
)
def test_openrouter_suffix_makes_cost_unknown(route, model_id):
    _assert_cost_unknown(_config({"max_output_tokens": 10}, model=model_id, **route))


@pytest.mark.parametrize(
    "model",
    [
        {"provider": "openrouter", "model": "vendor/model"},
        {"provider": "openrouter", "model": "vendor/nitro"},
        {"provider": "openrouter", "model": "vendor/model:free"},
        {"model": "vendor/model:nitro"},
        {"model": "vendor/model:online", "base_url": "https://notopenrouter.ai/v1"},
    ],
)
def test_other_models_and_hosts_keep_a_known_cost(model):
    assert _maximum({}, **model) is not None


@pytest.mark.parametrize("route", OPENROUTER_ROUTES)
@pytest.mark.parametrize("provider_options", [{}, {"service_tier": "priority"}])
def test_an_owner_priority_price_covers_nitro(route, provider_options):
    assert (
        _maximum(
            {"provider_options": provider_options},
            model="vendor/model:nitro",
            pricing_metadata={"service_tier": "priority"},
            **route,
        )
        is not None
    )


@pytest.mark.parametrize(
    "priced,provider_options",
    [
        ("flex", {}),
        ("flex", {"service_tier": "flex"}),
        ("priority", {"service_tier": "default"}),
        ("default", {}),
        ("default", {"service_tier": "default"}),
    ],
)
def test_a_price_for_another_tier_does_not_cover_nitro(priced, provider_options):
    _assert_cost_unknown(
        _config(
            {"max_output_tokens": 10, "provider_options": provider_options},
            provider="openrouter",
            model="vendor/model:nitro",
            pricing_metadata={"service_tier": priced},
        )
    )


def test_a_refusal_names_the_nitro_suffix():
    config = _config(
        {"max_output_tokens": 10}, provider="openrouter", model="vendor/model:nitro"
    )

    with pytest.raises(ValueError, match="the :nitro model suffix"):
        check_budget(config)


def test_a_switched_off_search_leaves_the_cost_known():
    options = {"enable_search": False, "tools": [], "plugins": []}

    assert _maximum({"provider_options": options}) is not None


@pytest.mark.parametrize(
    "request_options,setting",
    [
        ({"max_output_tokens": None}, "request.max_output_tokens"),
        ({"max_tokens": 0}, "request.max_tokens"),
        (
            {"provider_options": {"cachedContent": "c"}},
            "request.provider_options.cachedContent",
        ),
        (
            {"provider_options": {"web_search_options": {}}},
            "request.provider_options.web_search_options",
        ),
    ],
)
def test_refusal_names_the_setting(request_options, setting):
    with pytest.raises(ValueError) as refusal:
        check_budget(_config(request_options))

    message = str(refusal.value)
    assert setting in message
    assert "cannot enforce max_estimated_cost_usd" in message
    assert "pricing is unknown" not in message


@pytest.mark.parametrize("limit", [None, "100", 1.5, 0])
def test_gemini_4_says_what_the_limit_must_be(limit):
    client = create_client(
        {
            **PROVIDER_DEFAULTS["gemini"],
            "provider": "gemini",
            "model": "gemini-4-carbon",
        },
        10,
    )

    with pytest.raises(ValueError, match=r"request.max_output_tokens"):
        client.body("hi", {"max_output_tokens": limit})


@pytest.mark.parametrize(
    "model_id,author",
    [
        ("x-ai/grok-4.7", "xai"),
        ("minimax/minimax-m4", "minimax"),
        ("moonshotai/kimi-k3.1-pro", "moonshot"),
        ("anthropic/claude-sonnet-5.6", "anthropic"),
        ("google/gemini-4-carbon", "gemini"),
        ("qwen/qwen3.8-max", "qwen"),
        ("~x-ai/grok-latest", "xai"),
    ],
)
def test_openrouter_allows_for_what_the_models_author_adds(model_id, author):
    def allowance(**model):
        config = _config({"max_output_tokens": 1}, "", output_rate=0, **model)
        return estimate_budget(config)["maximum_estimated_cost_usd"]

    routed = allowance(
        provider="openrouter",
        model=model_id,
        base_url=PROVIDER_DEFAULTS["openrouter"]["base_url"],
    )
    direct = allowance(
        provider=author,
        base_url=PROVIDER_DEFAULTS[author]["base_url"],
        **_model_for(author, "priced-model"),
    )

    assert routed == direct


def test_search_in_mode_off_leaves_the_cost_known():
    options = {"search_parameters": {"mode": "off"}}

    assert _maximum({"provider_options": options}) is not None


@pytest.mark.parametrize(
    "model,provider_options",
    [
        ({"provider": "xai"}, {"search_parameters": {}}),
        ({}, {"search_parameters": {}}),
        ({"adapter": "openai_responses"}, {"search_parameters": {}}),
        ({"provider": "openrouter"}, {"all": {"search_parameters": {}}}),
        ({"provider": "xai"}, {"xai": {"search_parameters": {}}}),
        ({"provider": "xai"}, {"search_parameters": False}),
        ({"provider": "xai"}, {"search_parameters": {"sources": []}}),
    ],
)
def test_search_parameters_without_mode_off_make_cost_unknown(model, provider_options):
    _assert_cost_unknown(
        _config(
            {"max_output_tokens": 10, "provider_options": provider_options}, **model
        )
    )


def test_null_search_parameters_leave_the_cost_known():
    assert _maximum({"provider_options": {"search_parameters": None}}) is not None


def _cli_dry_run(config, tmp_path, monkeypatch):
    (tmp_path / "benchmark.json").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv", ["llm-preflight", "benchmark.json", "--dry-run", "--no-env-file"]
    )
    with pytest.raises(SystemExit) as exit_:
        cli.main()
    return exit_.value.code


def _tier(rate, up_to=None, **more):
    tier = {"input_cost_per_million": rate, "output_cost_per_million": 0, **more}
    return tier if up_to is None else {"up_to_input_tokens": up_to, **tier}


def test_maximum_covers_a_dearer_smaller_tier(tmp_path, monkeypatch, capsys):
    config = _config(
        {"max_output_tokens": 1},
        "word " * 40,
        pricing_tiers=[_tier(PER_TOKEN * 100, 100), _tier(PER_TOKEN)],
    )
    config["max_estimated_cost_usd"] = 1000

    assert _cli_dry_run(config, tmp_path, monkeypatch) == 2
    assert "max_estimated_cost_usd" in capsys.readouterr().err


def test_maximum_is_never_below_the_estimate_for_random_tiers():
    rng = random.Random(1327)
    for _ in range(300):
        limits = sorted(rng.sample(range(1, 250), rng.randint(1, 4)))
        tiers = [
            {
                "up_to_input_tokens": limit,
                "input_cost_per_million": rng.randint(0, 50) * PER_TOKEN,
                "output_cost_per_million": rng.randint(0, 50) * PER_TOKEN,
            }
            for limit in limits
        ]
        for tier in tiers:
            if rng.random() < 0.5:
                tier["cached_input_cost_per_million"] = rng.randint(0, 80) * PER_TOKEN
        if rng.random() < 0.5:
            del tiers[-1]["up_to_input_tokens"]
        config = _config(
            {"max_output_tokens": 3}, "x" * rng.randint(0, 200), pricing_tiers=tiers
        )
        budget = estimate_budget(config)
        maximum = budget["maximum_estimated_cost_usd"]
        if maximum is None:
            continue
        assert maximum >= budget["estimated_cost_usd"], tiers
        model = resolve_models(config)[0]
        # The same prompt's token maximum: bytes plus the provider allowance.
        for tokens in range(len(config["prompt"]) + 33):
            for cached in (0, tokens):
                sample = {
                    "input_tokens": tokens,
                    "output_tokens": 3,
                    "cached_input_tokens": cached,
                }
                assert maximum >= estimate_sample_cost(sample, model) - 1e-6, tiers


def test_maximum_covers_a_cache_read_rate_above_the_input_rate():
    config = _config(
        {"max_output_tokens": 1},
        output_rate=0,
        cached_input_cost_per_million=PER_TOKEN * 10,
    )

    budget = estimate_budget(config)

    # 5 bytes plus 32 tokens, all read from the cache.
    assert budget["maximum_estimated_cost_usd"] == pytest.approx(370)


def test_maximum_is_not_below_an_escaped_system_prompt():
    config = _config(
        {
            "max_output_tokens": 1,
            "system_prompt": [{"type": "text", "text": "\x7f" * 400}],
        },
        output_rate=0,
    )

    budget = estimate_budget(config)

    assert budget["maximum_estimated_cost_usd"] >= budget["estimated_cost_usd"]


def test_unpriced_tier_in_reach_makes_the_maximum_unknown():
    config = _config(
        {"max_output_tokens": 1},
        "word " * 40,
        pricing_tiers=[_tier(None, 100), _tier(PER_TOKEN)],
    )

    assert estimate_budget(config)["maximum_estimated_cost_usd"] is None


def test_one_unknown_prompt_makes_the_whole_maximum_unknown():
    config = _config(
        {"max_output_tokens": 1},
        pricing_tiers=[_tier(PER_TOKEN, 100), _tier(None)],
    )
    del config["prompt"]
    config["prompts"] = [
        {"name": "short", "prompt": "hi"},
        {"name": "long", "prompt": "word " * 40},
    ]
    config["profiles"] = ["short", "long"]

    assert estimate_budget(config)["maximum_estimated_cost_usd"] is None


@pytest.mark.parametrize(
    "limit", [float("inf"), [200], "200k"], ids=["infinity", "list", "text"]
)
def test_a_limit_out_of_reach_is_not_read(limit):
    model = {"pricing_tiers": [_tier(PER_TOKEN, 1000), _tier(PER_TOKEN, limit)]}

    assert tier_ends(model, 37) == []


def test_unread_dearer_tier_is_refused_under_a_cost_limit(
    tmp_path, monkeypatch, capsys, own_results
):
    def no_request(*_):
        raise AssertionError("no request may be sent")

    monkeypatch.setattr(MockClient, "run", no_request)
    config = _config(
        {"max_output_tokens": 1},
        "word " * 2000,
        pricing_tiers=[_tier(1), _tier(PER_TOKEN, 100)],
    )
    config["max_estimated_cost_usd"] = 1
    config["models"] = [{**config["models"][0], "provider": "mock"}]
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv", ["llm-preflight", str(path), "--no-save", "--no-env-file"]
    )

    with pytest.raises(SystemExit) as exit_:
        cli.main()

    assert exit_.value.code == 2
    assert "pricing_tiers[0].up_to_input_tokens" in capsys.readouterr().err


def _tier_config(provider_options, **model):
    return _config(
        {"max_output_tokens": 10, "provider_options": provider_options}, **model
    )


@pytest.mark.parametrize(
    "model,provider_options,key",
    [
        ({"provider": "gemini"}, {"service_tier": "priority"}, "service_tier"),
        ({"provider": "gemini"}, {"serviceTier": "priority"}, "serviceTier"),
        ({"provider": "openrouter"}, {"service_tier": "flex"}, "service_tier"),
        ({"provider": "xai"}, {"service_tier": "priority"}, "service_tier"),
        ({}, {"service_tier": ["default"]}, "service_tier"),
        ({}, {"all": {"speed": "fast"}}, "speed"),
        ({"provider": "openai"}, {"service_tier": "priority"}, "service_tier"),
        (
            {"provider": "openai", "adapter": "openai_responses"},
            {"openai": {"service_tier": "flex"}},
            "service_tier",
        ),
    ],
)
def test_dearer_tier_makes_cost_unknown(model, provider_options, key):
    config = _tier_config(provider_options, **model)

    _assert_cost_unknown(config)
    with pytest.raises(ValueError, match=rf"request\.provider_options\.{key}"):
        check_budget(config)


@pytest.mark.parametrize(
    "model,provider_options",
    [
        *[
            ({}, {"service_tier": value})
            for value in (
                None,
                "auto",
                "default",
                "standard",
                "standard_only",
                "unspecified",
            )
        ],
        ({"provider": "anthropic"}, {"service_tier": "auto"}),
        ({"provider": "anthropic"}, {"service_tier": "standard_only"}),
    ],
)
def test_standard_tier_values_leave_the_cost_known(model, provider_options):
    config = _tier_config(provider_options, **model)

    assert estimate_budget(config)["maximum_estimated_cost_usd"] is not None


def test_owner_price_for_the_tier_leaves_the_cost_known():
    metadata = {"service_tier": "priority"}
    same = _tier_config({"service_tier": "priority"}, pricing_metadata=metadata)
    other = _tier_config({"service_tier": "flex"}, pricing_metadata=metadata)

    assert estimate_budget(same)["maximum_estimated_cost_usd"] is not None
    _assert_cost_unknown(other)


@pytest.mark.parametrize(
    "provider_options",
    [
        {},
        {"service_tier": "default"},
        {"service_tier": "flex", "speed": "standard"},
        {"gemini": {"service_tier": "flex"}},
    ],
)
def test_a_cheaper_tier_price_needs_that_tier_sent(provider_options):
    config = _tier_config(provider_options, pricing_metadata={"service_tier": "flex"})

    _assert_cost_unknown(config)
    with pytest.raises(ValueError, match=r"pricing_metadata\.service_tier"):
        check_budget(config)


def test_the_sent_tier_the_owner_priced_is_known():
    metadata = {"service_tier": "flex"}
    config = _tier_config({"service_tier": "flex"}, pricing_metadata=metadata)

    assert estimate_budget(config)["maximum_estimated_cost_usd"] is not None


@pytest.mark.parametrize(
    "provider,allowance", [("gemini", 64), ("qwen", 64), ("xai", 2000)]
)
def test_maximum_allows_for_what_each_provider_adds(provider, allowance):
    base_url = PROVIDER_DEFAULTS[provider]["base_url"]

    # An empty prompt leaves the allowance alone.
    config = _config(
        {"max_output_tokens": 1},
        "",
        output_rate=0,
        provider=provider,
        base_url=base_url,
        **_model_for(provider, "priced-model"),
    )

    budget = estimate_budget(config)
    assert budget["maximum_estimated_cost_usd"] == pytest.approx(allowance)


def test_maximum_counts_non_ascii_options_as_their_bytes():
    options = {"response_format": {"description": "ы" * 100}}

    added = _maximum({"provider_options": options}) - _maximum({})

    sent = json.dumps(options, ensure_ascii=False, separators=(",", ":"))
    assert added == pytest.approx(len(sent.encode()))


TOOL = {"type": "function", "function": {"name": "f", "parameters": {}}}


def _route_model(route):
    model = {
        **PROVIDER_DEFAULTS.get(route["provider"], {}),
        **route,
        **_model_for(route["provider"], "some-model"),
    }
    model["base_url"] = BASE_URLS.get(
        route["provider"], model.get("base_url", "https://llm.example.test/v1")
    )
    return model


def _takes_tools(route):
    try:
        validate_native_request_options(
            _route_model(route), {"provider_options": {"tools": [TOOL]}}
        )
    except ValueError:
        return False
    return True


# A native OpenAI route and a routed Responses one take tools among the others.
TOOL_ROUTES = [route for route in ROUTES if _takes_tools(route)] + [
    {"provider": "openrouter", "adapter": "openai_responses"},
    {"provider": "openai_compatible"},
]


def _added_by(options, **model):
    """What these provider options add to the maximum, in input tokens."""
    return _maximum({"provider_options": options}, **model) - _maximum({}, **model)


def _bytes(options):
    return len(json.dumps(options, separators=(",", ":")).encode())


@pytest.mark.parametrize(
    "route", TOOL_ROUTES, ids=lambda route: "-".join(route.values())
)
def test_maximum_allows_for_a_providers_tool_instructions(route):
    options = {"tools": [TOOL]}

    added = _added_by(options, **_route_model(route))

    assert added == pytest.approx(_bytes(options) + 1250)


@pytest.mark.parametrize("provider", ["openai_compatible", "deepseek"])
def test_legacy_functions_get_the_tool_allowance(provider):
    options = {"functions": [{"name": "f"}]}

    added = _added_by(options, **_route_model({"provider": provider}))

    assert added == pytest.approx(_bytes(options) + 1250)


def test_tool_allowance_covers_the_published_figure():
    # 804 is the most Anthropic publishes. Half again is the margin.
    options = {"tools": [TOOL]}
    model = _route_model({"provider": "anthropic"})

    assert _added_by(options, **model) - _bytes(options) >= 1.5 * 804


def test_tool_allowance_is_added_once_a_request():
    one, two = {"tools": [TOOL]}, {"tools": [TOOL, TOOL]}

    difference = _added_by(two) - _added_by(one)

    assert difference == pytest.approx(_bytes(two) - _bytes(one))


@pytest.mark.parametrize(
    "request_options,maximum",
    [
        ({}, 37),
        ({"provider_options": {"tools": []}}, 49),
        ({"provider_options": {"functions": []}}, 53),
        ({"provider_options": {"response_format": {"type": "json_object"}}}, 79),
    ],
)
def test_requests_without_tools_keep_their_maximum(request_options, maximum):
    assert _maximum(request_options) == pytest.approx(maximum)


def test_tool_allowance_leaves_the_estimate_alone():
    plain = estimate_budget(_config({}))
    tools = estimate_budget(_config({"provider_options": {"tools": [TOOL]}}))

    assert tools["estimated_cost_usd"] == plain["estimated_cost_usd"]


def test_tool_allowance_counts_every_attempt():
    options = {"provider_options": {"tools": [TOOL]}}

    once = _maximum(options)
    twice = _maximum({**options, "retry": {"max_attempts": 2}})

    assert twice == pytest.approx(2 * once)


# The figures a receipt hashes. `sum` rounds differently from Python 3.12.
def _plan_with_rates(*rates):
    config = _config(
        {"max_output_tokens": 120, "retry": {"max_attempts": 2}},
        prompt="Summarize this ticket in one sentence.",
    )
    config.update(repetitions=5, warmups=1)
    config["models"] = [
        {
            **config["models"][0],
            "model": f"priced-model-{index}",
            "input_cost_per_million": input_rate,
            "output_cost_per_million": output_rate,
        }
        for index, (input_rate, output_rate) in enumerate(rates)
    ]
    return config


@pytest.mark.parametrize(
    "rates,estimate,maximum",
    [
        ([(1.25, 10.0)], 0.0072675000000000005, 0.01545),
        (
            [(8, 40), (3, 15), (0.21, 0.6)],
            0.040637339999999994,
            0.0894804,
        ),
    ],
)
def test_cost_totals_are_the_same_on_every_python(rates, estimate, maximum):
    budget = estimate_budget(_plan_with_rates(*rates))

    assert budget["estimated_cost_usd"] == estimate
    assert budget["maximum_estimated_cost_usd"] == maximum


def test_cost_cap_equal_to_the_maximum_is_allowed():
    config = _plan_with_rates((1.25, 10.0))
    config["max_estimated_cost_usd"] = 0.01545

    assert check_budget(config)["maximum_estimated_cost_usd"] == 0.01545


def test_cost_totals_of_no_models_stay_zero():
    budget = estimate_budget(_config({}), models=[])

    assert json.dumps(budget["estimated_cost_usd"]) == "0"
    assert json.dumps(budget["maximum_estimated_cost_usd"]) == "0"


@pytest.mark.parametrize(
    "character,tokens",
    [
        ("\u0870", 2),
        ("\U0001e030", 2),
        ("\u2ffc", 8),
        ("\U0001fae9", 8),
        ("\u4dc0", 2),
    ],
)
def test_estimate_counts_new_characters_the_same_on_every_python(character, tokens):
    text = character * 8
    for options, prompt in (({}, text), ({"system_prompt": text}, "")):
        config = _config({"max_output_tokens": 1, **options}, prompt, output_rate=0)

        assert estimate_budget(config)["estimated_cost_usd"] == tokens


# Unicode 16 made these wide. The estimate keeps the widths of Unicode 15.1.
_WIDE_SINCE_UNICODE_16 = [
    (0x2630, 0x2637),
    (0x268A, 0x268F),
    (0x4DC0, 0x4DFF),
    (0x1D300, 0x1D356),
    (0x1D360, 0x1D376),
]


def test_wide_characters_match_unicode():
    wrong = []
    for code in range(0x110000):
        character = chr(code)
        if unicodedata.category(character) == "Cn" or any(
            first <= code <= last for first, last in _WIDE_SINCE_UNICODE_16
        ):
            continue
        wide = unicodedata.east_asian_width(character) in {"W", "F"}
        if estimate_prompt_tokens(character * 4) != (4 if wide else 1):
            wrong.append(f"U+{code:04X}")

    assert wrong == []


@pytest.mark.parametrize("text,tokens", [("", 0), ("\udc80" * 8, 2)])
def test_estimate_of_empty_text_and_lone_surrogates(text, tokens):
    assert estimate_prompt_tokens(text) == tokens


@pytest.mark.parametrize("repetitions,price,total", [(0, 1.0, "0"), (2, 0, "0.0")])
def test_cost_totals_of_no_requests_stay_zero(repetitions, price, total):
    config = _config({}, output_rate=price, input_cost_per_million=price)
    config["repetitions"] = repetitions

    budget = estimate_budget(config)

    assert json.dumps(budget["estimated_cost_usd"]) == total
    assert json.dumps(budget["maximum_estimated_cost_usd"]) == total


def _saved_openrouter(source="live catalog", **extra):
    return {
        "provider": "openrouter",
        "model": "vendor/long",
        "input_cost_per_million": PER_TOKEN,
        "output_cost_per_million": 0,
        "pricing_metadata": {"source": source},
        **extra,
    }


@pytest.mark.parametrize(("below", "rate"), [(0, 1), (1, 3)], ids=["at", "above"])
def test_openrouter_long_prompt_maximum_uses_the_listed_rate(below, rate, monkeypatch):
    config = _config({"max_output_tokens": 1}, "word " * 100, output_rate=0)
    size = int(estimate_budget(config)["maximum_estimated_cost_usd"])
    listing = {
        "data": [
            {
                "id": "vendor/long",
                "pricing": {
                    "prompt": "1",
                    "completion": "0",
                    "overrides": [{"min_prompt_tokens": size - below, "prompt": "3"}],
                },
            }
        ]
    }
    monkeypatch.setattr("llm_preflight.catalog._get_json", lambda *a, **k: listing)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    config["discovery"] = [{"provider": "openrouter", "limit": 1}]
    config["models"] = []

    budget = estimate_budget(config)

    assert budget["maximum_estimated_cost_usd"] == rate * size


@pytest.mark.parametrize("source", ["live catalog", "openrouter routed"])
def test_saved_catalog_price_is_unknown_above_32000_tokens(source):
    saved = _saved_openrouter(source)
    at = {"input_tokens": 32_000, "output_tokens": 0}
    above = {"input_tokens": 32_001, "output_tokens": 0}
    tier = {"input_cost_per_million": PER_TOKEN, "output_cost_per_million": 0}

    assert estimate_sample_cost(at, saved) == 32_000
    assert estimate_sample_cost(above, saved) is None
    for known in (
        {**saved, "pricing_tiers": [tier]},
        _saved_openrouter("user override"),
        {**saved, "pricing_metadata": {"source": source, "prompt_sizes": "all"}},
    ):
        assert estimate_sample_cost(above, known) == 32_001


def test_cost_limit_refusal_names_pricing_refresh():
    config = _config({"max_output_tokens": 1}, "a" * 40_000)
    config["models"] = [_saved_openrouter()]

    with pytest.raises(ValueError, match=r"'vendor/long'.*pricing-refresh.*--write"):
        check_budget(config)


@pytest.mark.parametrize(
    "way_out",
    [
        {"pricing_metadata": {"source": "user override"}},
        {
            "pricing_tiers": [
                {"input_cost_per_million": 1, "output_cost_per_million": 1}
            ]
        },
    ],
    ids=["user-override", "own-tiers"],
)
def test_cost_limit_refusal_names_the_way_out_without_a_refresh(way_out):
    config = _config({"max_output_tokens": 1}, "a" * 40_000)
    config["models"] = [_saved_openrouter()]
    with pytest.raises(ValueError, match=r'"user override".*pricing_tiers'):
        check_budget(config)
    config["models"] = [_saved_openrouter() | way_out]

    assert check_budget(config)["maximum_estimated_cost_usd"] > 0


def _listed_openrouter(monkeypatch, pricing, model_id="openai/long"):
    """A config whose one model is discovered from a listing with `pricing`."""
    listing = {"data": [{"id": model_id, "pricing": pricing}]}
    monkeypatch.setattr("llm_preflight.catalog._get_json", lambda *a, **k: listing)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    config = _config({"max_output_tokens": 1}, "word " * 100)
    config["discovery"] = [{"provider": "openrouter", "limit": 1}]
    config["models"] = []
    return config


@pytest.mark.parametrize(("below", "rate"), [(0, 2), (1, 5)], ids=["at", "above"])
def test_openrouter_maximum_covers_the_listed_write_rate(below, rate, monkeypatch):
    pricing = {"prompt": "1", "completion": "0", "input_cache_write": "2"}
    config = _listed_openrouter(monkeypatch, pricing)
    size = estimate_budget(config)["maximum_estimated_cost_usd"]
    assert size % 2 == 0
    size = int(size) // 2
    pricing["overrides"] = [
        {"min_prompt_tokens": size - below, "input_cache_write": "5"}
    ]

    budget = estimate_budget(config)

    assert budget["maximum_estimated_cost_usd"] == rate * size


@pytest.mark.parametrize(("below", "rate"), [(0, 3), (1, 5)], ids=["at", "above"])
def test_openrouter_gemini_maximum_covers_input_and_storage(below, rate, monkeypatch):
    pricing = {"prompt": "1", "completion": "0", "input_cache_write": "2"}
    config = _listed_openrouter(monkeypatch, pricing, "google/gemini-x")
    size = estimate_budget(config)["maximum_estimated_cost_usd"]
    assert size % 3 == 0
    size = int(size) // 3
    pricing["overrides"] = [{"min_prompt_tokens": size - below, "prompt": "3"}]

    budget = estimate_budget(config)

    assert budget["maximum_estimated_cost_usd"] == rate * size


@pytest.mark.parametrize("source", ["live catalog", "openrouter routed"])
@pytest.mark.parametrize(
    "model_id",
    [
        "openai/long",
        "anthropic/long",
        "qwen/long",
        "~openai/long-latest",
        "google/gemini-x",
        "~google/gemini-x",
    ],
)
def test_saved_price_without_a_write_rate_is_unknown(source, model_id):
    saved = _saved_openrouter(source, model=model_id)
    config = _config({"max_output_tokens": 1})
    config["models"] = [saved]

    assert estimate_budget(config)["maximum_estimated_cost_usd"] is None
    with pytest.raises(ValueError) as refusal:
        check_budget(config)
    message = str(refusal.value)
    assert repr(model_id) in message
    assert "cache writes" in message
    assert "pricing-refresh CONFIG --write" in message
    assert "cache_write_input_cost_per_million" in message
    # A reply that reports no writes still has a known cost.
    assert estimate_sample_cost({"input_tokens": 5, "output_tokens": 0}, saved) == 5


@pytest.mark.parametrize(
    "saved",
    [
        _saved_openrouter(model="vendor/long"),
        _saved_openrouter(
            model="openai/long", cache_write_input_cost_per_million=PER_TOKEN
        ),
        _saved_openrouter("user override", model="openai/long"),
        _saved_openrouter(
            model="openai/long",
            pricing_metadata={"source": "live catalog", "prompt_sizes": "all"},
        ),
        _saved_openrouter(model="google/gemma-x"),
        _saved_openrouter("user override", model="google/gemini-x"),
        _saved_openrouter(
            model="google/gemini-x", cache_write_input_cost_per_million=PER_TOKEN
        ),
        _saved_openrouter(
            model="google/gemini-x",
            pricing_metadata={"source": "live catalog", "prompt_sizes": "all"},
        ),
    ],
    ids=[
        "other-author",
        "own-write-rate",
        "user-override",
        "read-by-this-version",
        "gemma",
        "gemini-user-override",
        "gemini-own-write-rate",
        "gemini-read-by-this-version",
    ],
)
def test_saved_price_that_covers_writes_is_known(saved):
    config = _config({"max_output_tokens": 1})
    config["models"] = [saved]

    assert estimate_budget(config)["maximum_estimated_cost_usd"] is not None


def _written_model(route):
    """A priced model that states a write rate, on each route."""
    if route == "openrouter":
        return _saved_openrouter(
            model="anthropic/long",
            cache_write_input_cost_per_million=PER_TOKEN,
            pricing_metadata={"source": "openrouter routed", "prompt_sizes": "all"},
        )
    provider, model_id = {
        "anthropic": ("anthropic", "claude-mythos-5-1"),
        "openai": ("openai", "gpt-6.2-sol"),
    }[route]
    return {"provider": provider, "model": model_id}


_CONTROL = {"type": "ephemeral"}


def _lifetime_request(place, ttl):
    control = {**_CONTROL, "ttl": ttl}
    if place == "top":
        return {"provider_options": {"cache_control": control}}
    if place == "tool":
        tool = {"type": "function", "function": {"name": "f"}, "cache_control": control}
        return {"provider_options": {"tools": [tool]}}
    if place == "options":
        return {"provider_options": {"prompt_cache_options": {"ttl": ttl}}}
    if place == "retention":
        return {"provider_options": {"prompt_cache_retention": ttl}}
    part = {"type": "text", "text": "x", "prompt_cache_breakpoint": {"ttl": ttl}}
    return {"system_prompt": [part]}


@pytest.mark.parametrize("route", ["openrouter", "anthropic", "openai"])
@pytest.mark.parametrize(
    ("place", "ttl", "setting"),
    [
        ("top", "1h", "request.provider_options.cache_control"),
        ("tool", "1h", "request.provider_options.tools"),
        ("options", "12h", "request.provider_options.prompt_cache_options"),
        ("retention", "24h", "request.provider_options.prompt_cache_retention"),
        ("system", "12h", "request.system_prompt"),
    ],
)
def test_longer_cache_lifetime_makes_the_cost_unknown(route, place, ttl, setting):
    model = _written_model(route)

    priced = resolve_pricing([model])["models"][0]
    assert longer_cache_settings(priced, _lifetime_request(place, ttl)) == [
        f"the cache lifetime in {setting}"
    ]


@pytest.mark.parametrize("route", ["openrouter", "anthropic", "openai"])
def test_longer_cache_lifetime_is_refused_under_a_cost_limit(route):
    model = _written_model(route)
    config = _config(
        {"max_output_tokens": 1, **_lifetime_request("top", "1h")}, output_rate=0
    )
    config["models"] = [model]

    assert estimate_budget(config)["maximum_estimated_cost_usd"] is None
    with pytest.raises(ValueError) as refusal:
        check_budget(config)
    message = str(refusal.value)
    assert "the cache lifetime in request.provider_options.cache_control" in message
    assert repr(model["model"]) in message
    assert "user override" in message
    assert "cache_write_input_cost_per_million" in message


@pytest.mark.parametrize(
    ("model", "request_options"),
    [
        (
            _written_model("openrouter"),
            {"provider_options": {"cache_control": _CONTROL}},
        ),
        (_written_model("openrouter"), _lifetime_request("top", "5m")),
        (_written_model("openrouter"), _lifetime_request("options", "30m")),
        (_written_model("openrouter"), _lifetime_request("retention", None)),
        (
            _saved_openrouter(
                "user override",
                model="anthropic/long",
                cache_write_input_cost_per_million=PER_TOKEN,
            ),
            _lifetime_request("top", "1h"),
        ),
        (_saved_openrouter(model="vendor/long"), _lifetime_request("top", "1h")),
        (
            _written_model("openrouter"),
            {
                "provider_options": {
                    "tools": [
                        {
                            "type": "function",
                            "function": {
                                "name": "f",
                                "parameters": {
                                    "properties": {
                                        "cache_control": {"type": "string"},
                                        "prompt_cache_retention": {"type": "string"},
                                    }
                                },
                            },
                        }
                    ]
                }
            },
        ),
    ],
    ids=["no-ttl", "5m", "30m", "null", "user-override", "no-write-rate", "parameter"],
)
def test_default_lifetime_and_owner_price_stay_known(model, request_options):
    assert longer_cache_settings(model, request_options) == []


@pytest.mark.parametrize(
    "rate",
    [{}, {"cache_write_input_cost_per_million": PER_TOKEN}],
    ids=["no-write-rate", "write-rate"],
)
def test_longer_lifetime_on_openrouter_gemini_is_unknown(rate):
    model = _saved_openrouter(
        "openrouter routed",
        model="google/gemini-x",
        pricing_metadata={"source": "openrouter routed", "prompt_sizes": "all"},
        **rate,
    )
    longer = _lifetime_request("top", "1h")

    assert longer_cache_settings(model, longer) == [
        "the cache lifetime in request.provider_options.cache_control"
    ]
    assert longer_cache_settings(model, _lifetime_request("top", "5m")) == []
    assert longer_cache_settings(model, {"provider_options": {}}) == []
    owned = {**model, "pricing_metadata": {"source": "user override"}}
    assert longer_cache_settings(owned, longer) == []


@pytest.mark.parametrize(
    "request_options",
    [
        _lifetime_request("top", "30m"),
        _lifetime_request("tool", "30m"),
        {"system_prompt": [{"type": "text", "cache_control": {"ttl": "30m"}}]},
    ],
    ids=["top", "tool", "system"],
)
def test_thirty_minutes_on_openrouter_gemini_is_unknown(request_options):
    model = _saved_openrouter(
        model="google/gemini-x", cache_write_input_cost_per_million=PER_TOKEN
    )
    config = _config({"max_output_tokens": 1, **request_options}, output_rate=0)
    config["models"] = [model]

    assert estimate_budget(config)["maximum_estimated_cost_usd"] is None


@pytest.mark.parametrize(
    ("model_id", "request_options"),
    [
        # OpenRouter drops this `ttl` toward Google.
        ("google/gemini-x", _lifetime_request("system", "30m")),
        ("google/gemma-x", _lifetime_request("top", "30m")),
        ("anthropic/long", _lifetime_request("top", "30m")),
    ],
    ids=["gemini-breakpoint", "gemma", "anthropic"],
)
def test_thirty_minutes_elsewhere_stays_known(model_id, request_options):
    model = _saved_openrouter(
        model=model_id, cache_write_input_cost_per_million=PER_TOKEN
    )

    assert longer_cache_settings(model, request_options) == []


@pytest.mark.parametrize(
    "rates",
    [
        {"cache_write_input_cost_per_million": PER_TOKEN / 2},
        {
            "pricing_tiers": [
                {
                    "input_cost_per_million": PER_TOKEN,
                    "output_cost_per_million": 0,
                    "cache_write_input_cost_per_million": PER_TOKEN / 2,
                }
            ]
        },
    ],
    ids=["model", "tier"],
)
@pytest.mark.parametrize("sizes", [{}, {"prompt_sizes": "all"}], ids=["old", "all"])
def test_saved_gemini_write_rate_below_input_is_unknown(rates, sizes):
    saved = _saved_openrouter(
        model="google/gemini-x",
        pricing_metadata={"source": "live catalog", **sizes},
        **rates,
    )
    config = _config({"max_output_tokens": 1})
    config["models"] = [saved]
    written = {"input_tokens": 5, "cache_write_input_tokens": 5, "output_tokens": 0}

    assert estimate_budget(config)["maximum_estimated_cost_usd"] is None
    assert estimate_sample_cost(written, saved) is None
    unwritten = {**written, "cache_write_input_tokens": 0}
    assert estimate_sample_cost(unwritten, saved) == 5
    owned = {**saved, "pricing_metadata": {"source": "user override"}}
    assert estimate_sample_cost(written, owned) == 2.5


def test_saved_gemini_write_rate_at_input_covers_a_dearer_size():
    """A refresh with no listed write price keeps a rate the tiers do not state."""
    tier = {"input_cost_per_million": 2 * PER_TOKEN, "output_cost_per_million": 0}
    saved = _saved_openrouter(
        model="google/gemini-x",
        pricing_metadata={"source": "live catalog", "prompt_sizes": "all"},
        cache_write_input_cost_per_million=PER_TOKEN,
        pricing_tiers=[{"up_to_input_tokens": 1, **tier}, tier],
    )
    written = {"input_tokens": 5, "cache_write_input_tokens": 5, "output_tokens": 0}

    assert estimate_sample_cost(written, saved) == 10


def _sonnet_config(**rate):
    config = _config(
        {"max_output_tokens": 1000, **_lifetime_request("top", "1h")}, output_rate=0
    )
    config["models"] = [{"provider": "anthropic", "model": "claude-sonnet-5-5", **rate}]
    return config


def test_own_write_rate_on_a_bundled_row_without_one_is_trusted():
    config = _sonnet_config(cache_write_input_cost_per_million=4)
    (model,) = resolve_models(config)
    writes = {
        "input_tokens": 1000,
        "cache_write_input_tokens": 1000,
        "cache_write_1h": True,
        "output_tokens": 0,
    }

    assert longer_cache_settings(model, config["request"]) == []
    # The owner's rate is above input, so it still raises the maximum.
    unwritten = _sonnet_config()
    del unwritten["request"]["provider_options"]
    assert (
        check_budget(config)["maximum_estimated_cost_usd"]
        > check_budget(unwritten)["maximum_estimated_cost_usd"]
    )
    assert estimate_sample_cost(writes, model) == pytest.approx(0.004)


def test_a_bundled_write_rate_that_starts_on_a_date_is_not_the_owners(monkeypatch):
    change = (date(2020, 1, 1), {"cache_write_input_cost_per_million": 5})
    monkeypatch.setitem(
        pricing.PUBLIC_PRICING_CHANGES, ("anthropic", "claude-sonnet-5-5"), change
    )
    (model,) = resolve_models(_sonnet_config())

    assert longer_cache_settings(model, _lifetime_request("top", "1h")) == [
        "the cache lifetime in request.provider_options.cache_control"
    ]


def test_a_bundled_null_write_rate_states_none():
    config = _config(
        {"max_output_tokens": 10, **_lifetime_request("top", "1h")}, output_rate=0
    )
    config["models"] = [{"provider": "qwen", "model": "qwen4-max"}]
    (model,) = resolve_models(config)

    assert longer_cache_settings(model, config["request"]) == []
    _assert_cost_unknown(config)


# Every bundled row of a provider that bills a write above input but states no rate.
UNRATED_WRITE_ROWS = sorted(
    key
    for key, row in pricing.BUNDLED_PRICES.items()
    if key[0] in ("anthropic", "qwen")
    and row.get("cache_write_input_cost_per_million") is None
)


def _write_request(place, ttl):
    control = {**_CONTROL, **({"ttl": ttl} if ttl else {})}
    if place == "top":
        return {"provider_options": {"cache_control": control}}
    if place == "tool":
        tool = {"type": "function", "function": {"name": "f"}, "cache_control": control}
        return {"provider_options": {"tools": [tool]}}
    return {"system_prompt": [{"type": "text", "text": "x", "cache_control": control}]}


def _row_config(provider, model_id, request, **model):
    config = _config({"max_output_tokens": 10, **request}, output_rate=0)
    config["models"] = [{"provider": provider, "model": model_id, **model}]
    return config


@pytest.mark.parametrize(("provider", "model_id"), UNRATED_WRITE_ROWS)
def test_a_requested_write_without_a_rate_is_unknown(provider, model_id):
    # Alibaba ignores a mark on a tool definition.
    places = ("top", "system") if provider == "qwen" else ("top", "tool", "system")
    for place in places:
        for ttl in (None, "5m", "1h"):
            config = _row_config(provider, model_id, _write_request(place, ttl))
            budget = estimate_budget(config)

            assert budget["estimated_cost_usd"] is None, (place, ttl)
            assert budget["maximum_estimated_cost_usd"] is None, (place, ttl)


@pytest.mark.parametrize(
    ("provider", "model_id", "place", "setting"),
    [
        (*row, place, setting)
        for row in (("anthropic", "claude-sonnet-5-5"), ("qwen", "qwen4-max"))
        for place, setting in (
            ("top", "request.provider_options.cache_control"),
            ("tool", "request.provider_options.tools"),
            ("system", "request.system_prompt"),
        )
        if (row[0], place) != ("qwen", "tool")
    ],
)
def test_a_requested_write_without_a_rate_is_refused_under_a_cost_limit(
    provider, model_id, place, setting
):
    config = _row_config(provider, model_id, _write_request(place, None))

    with pytest.raises(ValueError, match="cannot enforce") as refusal:
        check_budget(config)
    message = str(refusal.value)
    assert f"the cache write in {setting}" in message
    assert repr(model_id) in message
    assert "keep the request from writing" in message
    for key in ("input", "output", "cache_write_input"):
        assert f"{key}_cost_per_million" in message


_SESSION_CACHE = {"x-dashscope-session-cache": "enable"}
_PART = {"type": "text", "text": "x", "prompt_cache_breakpoint": {"mode": "explicit"}}


@pytest.mark.parametrize(
    ("request_options", "model", "setting"),
    [
        (
            {"provider_options": {"prompt_cache_options": {"mode": "implicit"}}},
            {},
            "request.provider_options.prompt_cache_options",
        ),
        ({"system_prompt": [_PART]}, {}, "request.system_prompt"),
        (
            {"provider_options": {"prompt_cache_options": {}}},
            {"adapter": "openai_responses"},
            "request.provider_options.prompt_cache_options",
        ),
        (
            {"provider_options": {"prompt_cache_options": {"ttl": "5m"}}},
            {"adapter": "openai_responses"},
            "request.provider_options.prompt_cache_options",
        ),
        (
            {},
            {"adapter": "openai_responses", "headers": _SESSION_CACHE},
            "the x-dashscope-session-cache header",
        ),
        (
            {},
            {
                "adapter": "openai_responses",
                "headers": {"X-DashScope-Session-Cache": "Enable"},
            },
            "the x-dashscope-session-cache header",
        ),
    ],
    ids=[
        "cache-options",
        "breakpoint",
        "responses-empty",
        "responses-no-mode",
        "header",
        "header-any-case",
    ],
)
def test_qwen_cache_options_breakpoint_and_session_header_ask_for_a_write(
    request_options, model, setting
):
    config = _row_config("qwen", "qwen4-max", request_options, **model)

    _assert_cost_unknown(config)
    with pytest.raises(ValueError, match=f"the cache write in {setting}"):
        check_budget(config)


@pytest.mark.parametrize(
    ("provider", "model_id", "request_options", "model"),
    [
        ("anthropic", "claude-sonnet-5-5", {}, {}),
        (
            "anthropic",
            "claude-sonnet-5-5",
            {"provider_options": {"cache_control": None}},
            {},
        ),
        (
            "anthropic",
            "claude-sonnet-5-5",
            {
                "provider_options": {
                    "tools": [
                        {
                            "name": "f",
                            "input_schema": {
                                "properties": {"cache_control": {"type": "string"}}
                            },
                        }
                    ]
                }
            },
            {},
        ),
        ("qwen", "qwen4-max", {"provider_options": {"prompt_cache_options": {}}}, {}),
        ("qwen", "qwen4-max", {}, {"headers": _SESSION_CACHE}),
        ("qwen", "qwen4-max", _write_request("tool", "1h"), {}),
        (
            "qwen",
            "qwen4-max",
            {"provider_options": {"prompt_cache_options": {"ttl": "5m"}}},
            {},
        ),
        (
            "qwen",
            "qwen4-max",
            {"provider_options": {"prompt_cache_options": {"mode": "explicit"}}},
            {},
        ),
        (
            "qwen",
            "qwen4-max",
            {"provider_options": {"prompt_cache_options": {"mode": "explicit"}}},
            {"adapter": "openai_responses"},
        ),
    ],
    ids=[
        "no-marker",
        "null",
        "tool-parameter",
        "empty-options",
        "chat-header",
        "qwen-tool-mark",
        "chat-ttl-only",
        "chat-explicit",
        "responses-explicit",
    ],
)
def test_requests_that_cannot_write_keep_their_cost(
    provider, model_id, request_options, model
):
    _assert_cost_known(_row_config(provider, model_id, request_options, **model))


@pytest.mark.parametrize(
    ("provider", "model_id"),
    [("openai", "gpt-5.5"), ("minimax", "MiniMax-M4"), ("deepseek", "deepseek-flash")],
)
def test_models_without_a_write_surcharge_keep_their_cost(provider, model_id):
    plain = _row_config(provider, model_id, {})
    marked = _row_config(
        provider, model_id, {"system_prompt": [{"type": "text", "text": "x"}]}
    )
    marked["request"]["system_prompt"][0]["cache_control"] = _CONTROL

    _assert_cost_known(plain)
    _assert_cost_known(marked)


@pytest.mark.parametrize(
    ("provider", "model_id", "rates"),
    [
        (
            "anthropic",
            "claude-sonnet-5-5",
            {"cache_write_input_cost_per_million": 4},
        ),
        (
            "qwen",
            "qwen4-max",
            {
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "cache_write_input_cost_per_million": 3,
            },
        ),
        (
            "anthropic",
            "claude-sonnet-5-5",
            {"input_cost_per_million": 1, "output_cost_per_million": 2},
        ),
    ],
    ids=["write-rate-alone", "all-rates", "own-price-without-write-rate"],
)
def test_owner_write_rate_keeps_the_cost_known(provider, model_id, rates):
    _assert_cost_known(
        _row_config(provider, model_id, _write_request("top", "1h"), **rates)
    )


TIER_ENDINGS = ["priority", "fast", "turbo", "highspeed", "prime", "flex", "ultrafast"]


def _routed(routing, *, route=OPENROUTER_ROUTES[0], options=None, **model):
    """A config whose request sends `routing` as OpenRouter's `provider` object."""
    return _config(
        {
            "max_output_tokens": 10,
            "provider_options": {"provider": routing, **(options or {})},
        },
        model="vendor/model",
        **route,
        **model,
    )


def _assert_cost_known(config):
    assert estimate_budget(config)["maximum_estimated_cost_usd"] is not None


@pytest.mark.parametrize("route", OPENROUTER_ROUTES)
@pytest.mark.parametrize("key", ["order", "only"])
@pytest.mark.parametrize("ending", TIER_ENDINGS)
def test_openrouter_tier_endpoint_makes_cost_unknown(route, key, ending):
    _assert_cost_unknown(_routed({key: [f"vendor/{ending}"]}, route=route))


@pytest.mark.parametrize(
    "routing,options",
    [
        ({"only": ["vendor/FAST"]}, {}),
        ({"order": ["vendor/us-east/Flex"]}, {}),
        ({"only": "vendor/fast"}, {}),
        ({"only": ["vendor", 7, "vendor/fast"]}, {}),
        ({"only": ["vendor/fast"]}, {"service_tier": "default"}),
    ],
)
def test_other_forms_of_a_tier_endpoint_make_cost_unknown(routing, options):
    _assert_cost_unknown(_routed(routing, options=options))


@pytest.mark.parametrize("key", ["order", "only"])
def test_a_refusal_names_the_provider_field(key):
    named = rf"request\.provider_options\.provider\.{key}"

    with pytest.raises(ValueError, match=named):
        check_budget(_routed({key: ["vendor/fast"]}))


@pytest.mark.parametrize(
    "routing",
    [
        {"only": ["vendor"]},
        {"only": ["vendor/fp8"]},
        {"order": ["vendor/us-east5"]},
        {"order": ["vendor/zdr"]},
        {"only": ["turbo"]},
        {"only": ["vendor/fast/us"]},
        {"only": []},
        {"order": None},
        {"only": {"vendor/fast": 1}},
        {"only": [7, None]},
        {},
        None,
        "vendor/fast",
    ],
)
def test_other_endpoint_names_keep_a_known_cost(routing):
    _assert_cost_known(_routed(routing))


def test_a_tier_endpoint_on_another_host_keeps_a_known_cost():
    _assert_cost_known(_routed({"only": ["vendor/fast"]}, route={}))


@pytest.mark.parametrize(
    "priced,routing,options",
    [
        *[
            (priced, {"only": [f"vendor/{ending}", f"other/{ending}"]}, {})
            for priced, ending in (
                ("priority", "fast"),
                ("priority", "turbo"),
                ("priority", "highspeed"),
                ("priority", "prime"),
                ("fast", "priority"),
                ("ultrafast", "ultrafast"),
                ("flex", "flex"),
            )
        ],
        ("priority", {"order": ["vendor/fast"]}, {"service_tier": "priority"}),
        ("priority", {"only": ["vendor"]}, {"service_tier": "priority"}),
        ("flex", {"order": ["vendor/flex"], "allow_fallbacks": False}, {}),
    ],
)
def test_an_owner_tier_price_covers_its_endpoint(priced, routing, options):
    metadata = {"service_tier": priced}

    _assert_cost_known(_routed(routing, options=options, pricing_metadata=metadata))


@pytest.mark.parametrize(
    "priced,routing,options",
    [
        ("priority", {"only": ["vendor/fast", "vendor"]}, {}),
        ("priority", {"order": ["vendor/fast"], "only": ["vendor"]}, {}),
        ("priority", {"only": ["vendor/fast", "vendor/flex"]}, {}),
        ("priority", {"only": ["vendor/ultrafast"]}, {}),
        ("ultrafast", {"only": ["vendor/fast"]}, {}),
        ("priority", {"only": ["vendor/fast"]}, {"service_tier": "default"}),
        ("fast", {"only": ["vendor/fast"]}, {"service_tier": "priority"}),
        (["priority"], {"only": ["vendor/fast"]}, {}),
    ],
)
def test_an_owner_tier_price_does_not_cover_a_mixed_list(priced, routing, options):
    metadata = {"service_tier": priced}

    _assert_cost_unknown(_routed(routing, options=options, pricing_metadata=metadata))


@pytest.mark.parametrize(
    "routing",
    [
        {"order": ["vendor/flex"]},
        {"order": ["vendor/flex"], "allow_fallbacks": True},
        {"order": ["vendor/flex"], "only": []},
    ],
)
def test_flex_order_needs_fallbacks_off(routing):
    _assert_cost_unknown(_routed(routing, pricing_metadata={"service_tier": "flex"}))


@pytest.mark.parametrize("route", OPENROUTER_ROUTES)
@pytest.mark.parametrize("tier", ["auto", "standard", "standard_only", "unspecified"])
def test_openrouter_auto_tier_makes_cost_unknown(route, tier):
    config = _config(
        {"max_output_tokens": 10, "provider_options": {"service_tier": tier}},
        model="vendor/model",
        **route,
    )

    _assert_cost_unknown(config)
    with pytest.raises(ValueError, match=r"request\.provider_options\.service_tier"):
        check_budget(config)


_HOUR_PRICED = [
    "minimax/minimax-m3.1-flash",
    "deepseek/deepseek-v4.1-flash-1214",
    "~deepseek/deepseek-flash-latest",
]


def test_openrouter_maximum_covers_the_dearest_hour(monkeypatch):
    cheap = {"prompt": "0.000001", "completion": "0.000001"}
    dear = {"prompt": "0.000002", "completion": "0.000002"}
    hours = [
        {"utc_start": 0, "utc_end": 1200, **cheap},
        {"utc_start": 1200, "utc_end": 0, **dear},
    ]
    payload = {
        "data": [{"id": "vendor/long", "pricing": {**cheap, "overrides": hours}}]
    }
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setattr("llm_preflight.catalog._get_json", lambda *a, **k: payload)
    (listed,) = discover_models({"provider": "openrouter", "limit": 1})
    config = _config({"max_output_tokens": 1})
    flat = {**config, "models": [_saved_openrouter(output_cost_per_million=1)]}
    (saved,), _ = apply_live_catalog_pricing(flat["models"], [listed])

    cost = estimate_budget({**config, "models": [saved]})

    dearest = {**_saved_openrouter(), "output_cost_per_million": 2}
    dearest["input_cost_per_million"] = 2
    dearest["pricing_metadata"] = {"source": "user override"}
    expected = estimate_budget({**config, "models": [dearest]})
    assert cost["estimated_cost_usd"] == expected["estimated_cost_usd"]
    assert cost["maximum_estimated_cost_usd"] == expected["maximum_estimated_cost_usd"]


@pytest.mark.parametrize("source", ["live catalog", "openrouter routed"])
@pytest.mark.parametrize("model_id", _HOUR_PRICED)
def test_saved_time_priced_model_is_unknown(model_id, source):
    saved = _saved_openrouter(source, model=model_id)
    config = _config({"max_output_tokens": 1})
    config["models"] = [saved]

    cost = estimate_budget(config)

    assert cost["estimated_cost_usd"] is None
    assert cost["maximum_estimated_cost_usd"] is None
    assert estimate_sample_cost({"input_tokens": 1, "output_tokens": 0}, saved) is None
    with pytest.raises(ValueError) as refused:
        check_budget(config)
    assert model_id in str(refused.value)
    assert "pricing-refresh CONFIG --write" in str(refused.value)
    assert '"user override"' in str(refused.value)


@pytest.mark.parametrize(
    "extra",
    [
        {"pricing_metadata": {"source": "user override"}},
        {"pricing_metadata": {"source": "live catalog", "prompt_sizes": "all"}},
        {"model": "deepseek/deepseek-v4.1-flash-1214:batch"},
        {"model": "minimax/minimax-m3.1"},
    ],
    ids=["owner", "read", "batch", "same-author"],
)
def test_saved_price_that_is_not_time_priced_stays_known(extra):
    saved = _saved_openrouter(model="minimax/minimax-m3.1-flash")
    saved.update(extra)
    config = _config({"max_output_tokens": 1})
    config["models"] = [saved]

    assert estimate_budget(config)["maximum_estimated_cost_usd"] is not None
    assert estimate_sample_cost({"input_tokens": 1, "output_tokens": 0}, saved) == 1


def _refusal_and_reason(config, profile=None):
    plan = dry_run_plan(config, profile)
    return plan["budget_limits"]["violations"], plan.get("unknown_cost_reason")


@pytest.mark.parametrize(
    "config",
    [
        _config({"provider_options": {"service_tier": "flex"}}),
        _config({"max_output_tokens": None}),
        _config({}, model="vendor/model:online", provider="openrouter"),
        _config({}, model="openai/long", pricing_metadata={"source": "live catalog"}),
    ],
    ids=["flex", "null-limit", "online", "saved-price-without-write-rate"],
)
def test_dry_run_reason_matches_the_refusal(config):
    violations, reason = _refusal_and_reason(config)

    assert reason is not None
    assert violations == [f"{reason}; cannot enforce max_estimated_cost_usd"]


def test_dry_run_reason_covers_a_setting_in_the_selected_profile():
    config = _config({})
    del config["prompt"]
    config["prompts"] = [{"name": "flex", "prompt": "hi"}]
    config["profiles"] = ["flex"]
    config["prompts"][0]["request"] = {"provider_options": {"service_tier": "flex"}}

    _, reason = _refusal_and_reason(config)

    assert reason is not None
    assert "request.provider_options.service_tier" in reason


def _geo_config(geo, **model):
    config = _config({"provider_options": {"inference_geo": geo}})
    config["models"] = [{"provider": "anthropic", "model": "claude-opus-5-6", **model}]
    return config


def test_dry_run_names_an_inference_geo_without_a_price():
    config = _geo_config("eu")
    reason = "the cost is unknown because of request.provider_options.inference_geo"

    violations, named = _refusal_and_reason(config)
    del config["max_estimated_cost_usd"]
    text = reporting.format_dry_run_plan(dry_run_plan(config))

    assert named == reason
    assert violations == [f"{reason}; cannot enforce max_estimated_cost_usd"]
    assert f"Cost: unavailable; {reason}" in text.splitlines()


@pytest.mark.parametrize(
    "config",
    [
        _geo_config("us"),
        _geo_config("global"),
        _geo_config(""),
        _geo_config("eu", input_cost_per_million=1, output_cost_per_million=1),
    ],
    ids=["us", "global", "empty", "owner-price"],
)
def test_a_priced_inference_geo_keeps_the_cost_known(config):
    plan = dry_run_plan(config)

    assert plan["maximum_estimated_cost_usd"] is not None
    assert "unknown_cost_reason" not in plan


def test_dry_run_keeps_the_reason_when_only_the_maximum_is_unknown():
    config = _config({"max_output_tokens": 1}, "word " * 8000)
    del config["max_estimated_cost_usd"]
    config["models"] = [_saved_openrouter()]

    plan = dry_run_plan(config)

    assert plan["estimated_cost_usd"] is not None
    assert plan["maximum_estimated_cost_usd"] is None
    assert plan["unknown_cost_reason"].startswith("the cost of model 'vendor/long'")
    (line,) = [
        x
        for x in reporting.format_dry_run_plan(plan).splitlines()
        if x.startswith("Cost:")
    ]
    assert line.endswith(" nominal")


def _xai(model_id, request=None, **model):
    return _config(
        {"max_output_tokens": 1, **(request or {})},
        provider="xai",
        model=model_id,
        base_url=PROVIDER_DEFAULTS["xai"]["base_url"],
        **model,
    )


def _effort_none(adapter):
    if adapter:
        return {"provider_options": {"reasoning": {"effort": "none"}}}
    return {"provider_options": {"reasoning_effort": "none"}}


@pytest.mark.parametrize("adapter", [{}, {"adapter": "openai_responses"}])
@pytest.mark.parametrize(
    "model_id",
    [
        "grok-4.7",
        "grok-4.3",
        "grok-4.20-0309-reasoning",
        "grok-4.20-multi-agent-0309",
        "grok-unlisted",
    ],
)
def test_xai_reasoning_model_has_no_maximum_cost(model_id, adapter):
    config = _xai(model_id, **adapter)

    _assert_cost_unknown(config)
    with pytest.raises(ValueError, match=rf"reasoning of xAI model '{model_id}'"):
        check_budget(config)


@pytest.mark.parametrize(
    "model_id,request_options,adapter",
    [
        ("grok-4.20-0309-non-reasoning", {}, {}),
        (
            "grok-4.20-0309-non-reasoning",
            {},
            {"adapter": "openai_responses"},
        ),
        ("grok-4.3", _effort_none(None), {}),
        ("grok-4.3", _effort_none("responses"), {"adapter": "openai_responses"}),
    ],
)
def test_xai_with_reasoning_off_keeps_its_maximum(model_id, request_options, adapter):
    budget = check_budget(_xai(model_id, request_options, **adapter))

    assert budget["maximum_estimated_cost_usd"] is not None


@pytest.mark.parametrize(
    "model_id,request_options,adapter",
    [
        # Only grok-4.3 accepts "none"; the others answer it with HTTP 400.
        ("grok-4.7", _effort_none(None), {}),
        ("grok-4.3", {"provider_options": {"reasoning_effort": "low"}}, {}),
        # Each route reads its own spelling.
        ("grok-4.3", _effort_none("responses"), {}),
        ("grok-4.3", _effort_none(None), {"adapter": "openai_responses"}),
    ],
)
def test_xai_effort_that_does_not_turn_reasoning_off(
    model_id, request_options, adapter
):
    _assert_cost_unknown(_xai(model_id, request_options, **adapter))


@pytest.mark.parametrize("surface", ["cli", "mcp"])
def test_cost_limit_refuses_xai_reasoning_and_sends_nothing(
    tmp_path, monkeypatch, capsys, surface
):
    sent = []
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url", lambda *a, **k: sent.append(1)
    )
    monkeypatch.setenv("XAI_API_KEY", "test")
    monkeypatch.chdir(tmp_path)
    config = {
        "prompt": "hello",
        "max_estimated_cost_usd": 1,
        "models": [{"provider": "xai", "model": "grok-4.7"}],
    }
    Path("preflight.json").write_text(json.dumps(config))

    if surface == "cli":
        monkeypatch.setattr(
            "sys.argv", ["llm-preflight", "preflight.json", "--no-env-file"]
        )
        with pytest.raises(SystemExit) as exit_:
            cli.main()
        assert exit_.value.code == 2
        message = capsys.readouterr().err
    else:
        arguments = {"config": "preflight.json", "confirm_paid_run": True}
        params = {"name": "run_preflight", "arguments": arguments}
        response = mcp._response(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
            tmp_path,
        )
        message = json.dumps(response).replace("\\'", "'")

    assert "reasoning of xAI model 'grok-4.7'" in message
    assert sent == []


def _init_xai(tmp_path, monkeypatch, capsys, model_id):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv",
        [
            *("llm-preflight", "init", "grok.json", "--template", "provider"),
            *("--provider", "xai", "--model", model_id, "--api-key-env", "XAI_KEY"),
        ],
    )
    cli.main()
    return capsys.readouterr().err


@pytest.mark.parametrize(
    "model_id,fix",
    [
        ("grok-4.7", "Remove max_estimated_cost_usd from this starter."),
        (
            "grok-4.3",
            (
                "Remove max_estimated_cost_usd from this starter, or set "
                'reasoning_effort "none" in request.provider_options.'
            ),
        ),
    ],
)
def test_init_warns_that_its_cost_limit_refuses_xai_reasoning(
    tmp_path, monkeypatch, capsys, model_id, fix
):
    err = _init_xai(tmp_path, monkeypatch, capsys, model_id)

    assert err == (
        "Warning: the cost limit in this starter refuses it: "
        f"xai:{model_id} bills reasoning beyond any output limit. {fix}\n"
    )


def test_init_does_not_warn_for_an_xai_model_that_does_not_reason(
    tmp_path, monkeypatch, capsys
):
    assert _init_xai(tmp_path, monkeypatch, capsys, XAI_MODEL) == ""


def test_xai_responses_effort_none_allows_other_reasoning_settings():
    options = {"reasoning": {"effort": "none", "summary": "auto"}}
    config = _xai("grok-4.3", {"provider_options": options}, adapter="openai_responses")

    assert check_budget(config)["maximum_estimated_cost_usd"] is not None
