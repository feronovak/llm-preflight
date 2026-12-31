"""Deterministic native text contracts for the 2.23.0 provider cohort."""

import io
import json
import urllib.error
from pathlib import Path

import pytest

from llm_preflight.client import create_client, validate_native_request_options
from llm_preflight.plan import (
    check_budget,
    estimate_budget,
)
from llm_preflight.pricing import PUBLIC_PRICING, estimate_sample_cost

NATIVE_CASES = [
    (
        "moonshot",
        "kimi-k3.1-pro",
        "https://api.moonshot.ai/v1/chat/completions",
        "MOONSHOT_API_KEY",
        "max_tokens",
    ),
    (
        "moonshot",
        "kimi-k3.1-pro-highspeed",
        "https://api.moonshot.ai/v1/chat/completions",
        "MOONSHOT_API_KEY",
        "max_tokens",
    ),
    (
        "minimax",
        "MiniMax-M3.1-Flash",
        "https://api.minimax.io/v1/chat/completions",
        "MINIMAX_API_KEY",
        "max_completion_tokens",
    ),
    (
        "minimax",
        "MiniMax-M3",
        "https://api.minimax.io/v1/chat/completions",
        "MINIMAX_API_KEY",
        "max_completion_tokens",
    ),
    (
        "minimax",
        "MiniMax-M4",
        "https://api.minimax.io/v1/chat/completions",
        "MINIMAX_API_KEY",
        "max_completion_tokens",
    ),
    (
        "minimax",
        "MiniMax-M4-Highspeed",
        "https://api.minimax.io/v1/chat/completions",
        "MINIMAX_API_KEY",
        "max_completion_tokens",
    ),
    (
        "mistral",
        "mistral-large-4",
        "https://api.mistral.ai/v1/chat/completions",
        "MISTRAL_API_KEY",
        "max_tokens",
    ),
    (
        "cohere",
        "command-a-plus-05-2026",
        "https://api.cohere.com/v2/chat",
        "COHERE_API_KEY",
        "max_tokens",
    ),
]


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )


class Stream:
    def __init__(self, events):
        self.events = events

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def readline(self, size=-1):
        self._lines = getattr(self, "_lines", None) or iter(self)
        return next(self._lines, b"")

    def __iter__(self):
        return iter(
            [f"data: {json.dumps(event)}\n\n".encode() for event in self.events]
        )


def events_for(provider, model, usage=True, finish="stop"):
    if provider == "cohere":
        events = [
            {
                "type": "content-delta",
                "delta": {"message": {"content": {"text": "billing"}}},
            }
        ]
        end = {"finish_reason": "COMPLETE" if finish == "stop" else "MAX_TOKENS"}
        if usage:
            end["usage"] = {
                "billed_units": {"input_tokens": 1000, "output_tokens": 120},
                "tokens": {"input_tokens": 1100, "output_tokens": 120},
            }
        return [*events, {"type": "message-end", "delta": end}]
    events = [
        {
            "model": model,
            "choices": [{"delta": {"reasoning_content": "private reasoning"}}],
        },
        {"choices": [{"delta": {"content": "billing"}, "finish_reason": finish}]},
    ]
    if usage:
        events.append(
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 120,
                    "prompt_tokens_details": {"cached_tokens": 800},
                },
            }
        )
    return events


@pytest.mark.parametrize("provider,model,endpoint,key_env,limit_key", NATIVE_CASES)
@pytest.mark.parametrize("usage", [True, False])
def test_native_cohort_text_transport(
    monkeypatch, provider, model, endpoint, key_env, limit_key, usage
):
    captured = []
    monkeypatch.setenv(key_env, "fixture-key")

    def transport(request, timeout):
        captured.append(request)
        return Stream(events_for(provider, model, usage))

    monkeypatch.setattr("llm_preflight.transport.open_public_url", transport)
    client = create_client({"provider": provider, "model": model}, 10)
    sample = client.run(
        "I was charged twice.",
        {
            "system_prompt": "Return only the queue label.",
            "max_output_tokens": 512,
            "temperature": 0,
            "retry": {"max_attempts": 1},
            **(
                {"provider_options": {"mistral": {"top_p": 1}}}
                if provider == "mistral"
                else {}
            ),
        },
    )
    assert sample["ok"] is True
    assert sample["response"] == "billing"
    assert sample["input_tokens"] == (1000 if usage else None)
    assert sample["output_tokens"] == (120 if usage else None)
    assert captured[0].full_url == endpoint
    assert captured[0].get_header("Authorization") == "Bearer fixture-key"
    body = json.loads(captured[0].data)
    assert body["model"] == model
    assert body[limit_key] == 512
    assert body["messages"][0] == {
        "role": "system",
        "content": "Return only the queue label.",
    }
    assert body["stream"] is True
    if provider == "minimax":
        assert body["reasoning_split"] is True
    else:
        assert "reasoning_split" not in body
    if provider in {"minimax", "moonshot"}:
        assert "temperature" not in body
    if provider == "cohere":
        assert "stream_options" not in body
    if not usage:
        assert (
            estimate_sample_cost(
                sample, {"input_cost_per_million": 1, "output_cost_per_million": 1}
            )
            is None
        )


@pytest.mark.parametrize("provider,model,endpoint,key_env,limit_key", NATIVE_CASES)
@pytest.mark.parametrize(
    "failure",
    ["truncated", "limit", "event-error", "http401", "http429", "timeout", "malformed"],
)
def test_native_cohort_failures_are_not_success(
    monkeypatch, provider, model, endpoint, key_env, limit_key, failure
):
    monkeypatch.setenv(key_env, "fixture-key")

    def transport(request, timeout):
        if failure.startswith("http"):
            raise urllib.error.HTTPError(
                endpoint,
                int(failure[4:]),
                "fixture",
                {},
                io.BytesIO(b'{"error":"access denied"}'),
            )
        if failure == "timeout":
            raise TimeoutError("fixture timeout")
        if failure == "event-error":
            return Stream([{"error": {"message": "fixture error"}}])
        if failure == "malformed":
            return Stream([{"choices": "broken"}])
        events = events_for(
            provider, model, finish="length" if failure == "limit" else "stop"
        )
        return Stream(events[:1] if failure == "truncated" else events)

    monkeypatch.setattr("llm_preflight.transport.open_public_url", transport)
    sample = create_client({"provider": provider, "model": model}, 10).run(
        "hi", {"retry": {"max_attempts": 1}}
    )
    assert sample["ok"] is False
    assert sample["failure_category"] is not None
    assert sample["attempts"] == 1
    assert (
        estimate_sample_cost(
            sample, {"input_cost_per_million": 1, "output_cost_per_million": 1}
        )
        is None
    )


@pytest.mark.parametrize("provider,model,endpoint,key_env,limit_key", NATIVE_CASES)
@pytest.mark.parametrize(
    "field",
    [
        "model",
        "messages",
        "stream",
        "stream_options",
        "max_tokens",
        "max_completion_tokens",
        "max_output_tokens",
    ],
)
def test_native_provider_options_cannot_replace_planned_identity_or_limit(
    provider, model, endpoint, key_env, limit_key, field
):
    config = {"provider": provider, "model": model}
    options = {"provider_options": {provider: {field: "override"}}}
    with pytest.raises(ValueError, match="cannot override"):
        validate_native_request_options(config, options)
    with pytest.raises(ValueError, match="cannot override"):
        create_client(config, 10).body("hi", options)


@pytest.mark.parametrize(
    "provider,model",
    [
        ("openai", "gpt-4.1"),
        ("openrouter", "openai/gpt-4.1"),
        ("xai", "grok-4"),
        ("anthropic", "claude-sonnet-4-5"),
        ("openai_compatible", "local-model"),
    ],
)
@pytest.mark.parametrize(
    "field", ["max_tokens", "max_completion_tokens", "max_output_tokens"]
)
@pytest.mark.parametrize("form", ["flat", "all", "provider"])
def test_provider_options_cannot_raise_output_limit(provider, model, field, form):
    config = {"provider": provider, "model": model, "base_url": "https://host/v1"}
    settings = {field: 32000}
    if form != "flat":
        settings = {provider if form == "provider" else form: settings}
    options = {"max_output_tokens": 256, "provider_options": settings}
    with pytest.raises(ValueError, match=r"cannot override.*request.max_output_tokens"):
        create_client(config, 10).body("hi", options)


@pytest.mark.parametrize(
    "model,section",
    [
        ({}, "openai_compatible"),
        ({"adapter": "openai_responses"}, "openai"),
        ({"provider": "openai_compatible", "adapter": "openai_responses"}, "openai"),
        ({"provider": "openrouter", "adapter": "openai_responses"}, "openai"),
    ],
    ids=["no-provider", "responses-no-provider", "responses-compatible", "responses"],
)
def test_output_limit_is_refused_in_the_section_the_adapter_sends(model, section):
    config = {"model": "gpt-4.1", "base_url": "https://host/v1", **model}
    options = {"provider_options": {section: {"max_output_tokens": 32000}}}
    with pytest.raises(ValueError, match="cannot override"):
        create_client(config, 10).body("hi", options)
    with pytest.raises(ValueError, match="cannot override"):
        estimate_budget(
            {"prompt": "hi", "request": options, "models": [config]},
        )


@pytest.mark.parametrize("provider", ["openai", "openrouter"])
@pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens"])
def test_dry_run_estimate_refuses_provider_options_output_limit(provider, field):
    config = {
        "prompt": "hi",
        "max_estimated_cost_usd": 0.01,
        "request": {
            "max_output_tokens": 256,
            "provider_options": {field: 32000},
        },
        "models": [
            {
                "provider": provider,
                "model": "gpt-4.1",
                "input_cost_per_million": 2,
                "output_cost_per_million": 8,
            }
        ],
    }
    for plan in (estimate_budget, check_budget):
        with pytest.raises(ValueError, match="cannot override"):
            plan(config)


def test_gemini_output_limit_equal_to_the_planned_one_still_passes():
    options = {
        "max_output_tokens": 256,
        "provider_options": {"generationConfig": {"maxOutputTokens": 256}},
    }
    body = create_client({"provider": "gemini", "model": "gemini-2.5-flash"}, 10).body(
        "hi", options
    )
    assert body["generationConfig"]["maxOutputTokens"] == 256


def _assert_refused_before_any_request(model, options, match):
    with pytest.raises(ValueError, match=match):
        create_client(model, 10).body("hi", options)
    config = {"prompt": "hi", "request": options, "models": [model]}
    with pytest.raises(ValueError, match=match):
        estimate_budget(config)


@pytest.mark.parametrize("section", ["generationConfig", "generation_config"])
@pytest.mark.parametrize("field", ["maxOutputTokens", "max_output_tokens"])
def test_gemini_refuses_a_lower_output_limit(section, field):
    options = {
        "max_output_tokens": 256,
        "provider_options": {"gemini": {section: {field: 10}}},
    }
    _assert_refused_before_any_request(
        {"provider": "gemini", "model": "gemini-2.5-flash"},
        options,
        r"(set request.max_output_tokens instead of overriding|is not accepted)",
    )


def test_gemini_refuses_a_different_output_limit():
    options = {
        "max_output_tokens": 256,
        "provider_options": {
            "gemini": {"generationConfig": {"maxOutputTokens": 32000}}
        },
    }
    _assert_refused_before_any_request(
        {"provider": "gemini", "model": "gemini-2.5-flash"},
        options,
        r"set request.max_output_tokens instead of overriding",
    )


@pytest.mark.parametrize(
    "settings,match",
    [
        ({"generation_config": {}}, "use generationConfig"),
        ({"generation_config": {"maxOutputTokens": 256}}, "use generationConfig"),
        ({"generation_config": {"candidateCount": 4}}, "use generationConfig"),
        ({"generationConfig": {"candidate_count": 1}}, "use candidateCount"),
        ({"generationConfig": {"candidate_count": 4}}, "use candidateCount"),
        (
            {"generationConfig": {"max_output_tokens": 256}},
            "set request.max_output_tokens",
        ),
        (
            {"generationConfig": {"max_output_tokens": 32000}},
            "set request.max_output_tokens",
        ),
    ],
)
@pytest.mark.parametrize("form", ["flat", "all", "gemini"])
def test_gemini_refuses_snake_case_generation_fields(settings, match, form):
    if form != "flat":
        settings = {form: settings}
    _assert_refused_before_any_request(
        {"provider": "gemini", "model": "gemini-2.5-flash"},
        {"max_output_tokens": 256, "provider_options": settings},
        match,
    )


@pytest.mark.parametrize(
    "value",
    [[["maxOutputTokens", 32000]], [], "", None],
    ids=["pairs", "empty-list", "string", "null"],
)
@pytest.mark.parametrize("form", ["flat", "all", "gemini"])
def test_gemini_refuses_a_generation_config_that_is_not_an_object(value, form):
    settings = {"generationConfig": value}
    if form != "flat":
        settings = {form: settings}
    _assert_refused_before_any_request(
        {"provider": "gemini", "model": "gemini-2.5-flash"},
        {"max_output_tokens": 256, "provider_options": settings},
        "generationConfig must be an object",
    )


@pytest.mark.parametrize("value", [2, 0, True, None, "1"])
def test_gemini_refuses_several_candidates(value):
    _assert_refused_before_any_request(
        {"provider": "gemini", "model": "gemini-2.5-flash"},
        {"provider_options": {"generationConfig": {"candidateCount": value}}},
        "candidateCount must be 1",
    )


def test_gemini_single_candidate_still_passes():
    model = {"provider": "gemini", "model": "gemini-2.5-flash"}
    options = {"provider_options": {"generationConfig": {"candidateCount": 1}}}
    body = create_client(model, 10).body("hi", options)
    assert body["generationConfig"]["candidateCount"] == 1


_COUNT_ROUTES = [
    ("openai", "gpt-4.1"),
    ("openrouter", "openai/gpt-4.1"),
    ("xai", "grok-4"),
    ("openai_compatible", "local-model"),
    ("mistral", "mistral-large-3"),
    ("anthropic", "claude-sonnet-4-5"),
    ("gemini", "gemini-2.5-flash"),
]


@pytest.mark.parametrize("provider,model", _COUNT_ROUTES)
@pytest.mark.parametrize("value", [2, 0, True, None, "2"])
@pytest.mark.parametrize("form", ["flat", "all", "provider"])
def test_provider_options_cannot_request_several_completions(
    provider, model, value, form
):
    config = {"provider": provider, "model": model}
    if provider == "openai_compatible":
        config["base_url"] = "https://host/v1"
    settings = {"n": value}
    if form != "flat":
        settings = {provider if form == "provider" else form: settings}
    _assert_refused_before_any_request(
        config, {"provider_options": settings}, "provider_options n must be 1"
    )


@pytest.mark.parametrize(
    "provider,model",
    [*_COUNT_ROUTES, ("meta", "muse-spark-1.1"), ("moonshot", "kimi-k3.1-pro")],
)
def test_best_of_above_one_is_refused(provider, model):
    config = {"provider": provider, "model": model}
    if provider == "openai_compatible":
        config["base_url"] = "https://host/v1"
    _assert_refused_before_any_request(
        config,
        {"provider_options": {"best_of": 4}},
        "provider_options best_of must be 1",
    )


def test_responses_route_refuses_several_completions():
    _assert_refused_before_any_request(
        {
            "provider": "openrouter",
            "model": "openai/gpt-4.1",
            "adapter": "openai_responses",
        },
        {"provider_options": {"openai": {"n": 4}}},
        "provider_options n must be 1",
    )


def test_single_completion_still_passes():
    model = {"provider": "openai", "model": "gpt-4.1"}
    options = {"provider_options": {"n": 1, "best_of": 1}}
    body = create_client(model, 10).body("hi", options)
    assert (body["n"], body["best_of"]) == (1, 1)
    assert estimate_budget({"prompt": "hi", "request": options, "models": [model]})


@pytest.mark.parametrize("provider", ["openai", "openrouter"])
def test_dry_run_estimate_refuses_several_completions(provider):
    config = {
        "prompt": "hi",
        "max_estimated_cost_usd": 0.01,
        "request": {"max_output_tokens": 256, "provider_options": {"n": 4}},
        "models": [
            {
                "provider": provider,
                "model": "gpt-4.1",
                "input_cost_per_million": 2,
                "output_cost_per_million": 8,
            }
        ],
    }
    for plan in (estimate_budget, check_budget):
        with pytest.raises(ValueError, match="provider_options n must be 1"):
            plan(config)


@pytest.mark.parametrize("model", ["glm-5.3-flash", "glm-5.3-flashx"])
def test_glm_flash_reasoning_cannot_be_disabled(model):
    with pytest.raises(ValueError, match="reasoning"):
        create_client({"provider": "zai", "model": model}, 10).body(
            "hi", {"provider_options": {"zai": {"thinking": {"type": "disabled"}}}}
        )


def _moonshot_body(model, effort):
    options = {"provider_options": {"moonshot": {"reasoning_effort": effort}}}
    return create_client({"provider": "moonshot", "model": model}, 10).body(
        "hi", options
    )


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_kimi_flash_takes_all_five_reasoning_efforts(effort):
    assert _moonshot_body("kimi-k3.2-flash", effort)["reasoning_effort"] == effort


@pytest.mark.parametrize(
    "model,effort,levels",
    [
        ("kimi-k3.1-pro", "medium", "low, high, or max"),
        ("kimi-k3.1-pro-highspeed", "xhigh", "low, high, or max"),
        ("kimi-k3.2-flash", "minimal", "low, medium, high, xhigh, or max"),
    ],
)
def test_kimi_effort_refusal_names_the_model_and_its_levels(model, effort, levels):
    with pytest.raises(ValueError) as refusal:
        _moonshot_body(model, effort)

    assert str(refusal.value) == (
        f"{model} requires reasoning_effort {levels}; remove thinking"
    )


PRICES = [
    ("zai", "glm-5.3-flash", 0.15, 0.50, 0.03, None),
    ("zai", "glm-5.3-flashx", 0.37, 1.25, 0.075, None),
    ("anthropic", "claude-mythos-5-1", 10, 50, 0.25, 12.5),
    ("anthropic", "claude-mythos-5-2", 8, 40, 0.20, None),
    ("moonshot", "kimi-k3.1-pro", 2, 10, 0.20, 2),
    ("moonshot", "kimi-k3.1-pro-highspeed", 4, 20, 0.20, 4),
    ("moonshot", "kimi-k3.2-flash", 0.30, 1.20, 0.006, 0.30),
    ("minimax", "MiniMax-M3.1-Flash", 0.15, 0.60, 0.015, None),
    ("minimax", "MiniMax-M3", 0.30, 1.20, 0.06, None),
    ("minimax", "MiniMax-M4", 0.80, 3.10, 0.05, None),
    ("minimax", "MiniMax-M4-Highspeed", 1.60, 6.20, 0.10, None),
    ("mistral", "mistral-large-4", 0.70, 2.10, 0.07, None),
    ("mistral", "mistral-large-4-0", 0.70, 2.10, 0.07, None),
]


def test_kimi_flash_prices_reported_cache_writes():
    from llm_preflight.pricing import apply_public_pricing

    priced = apply_public_pricing({"provider": "moonshot", "model": "kimi-k3.2-flash"})
    sample = {
        "input_tokens": 1000,
        "output_tokens": 100,
    }

    sample["cache_write_input_tokens"] = 100

    assert estimate_sample_cost(sample, priced) == pytest.approx(0.00042)
    assert priced["pricing_metadata"]["source_url"] == (
        "https://platform.kimi.ai/docs/pricing/chat"
    )


@pytest.mark.parametrize(
    "provider,model,input_rate,output_rate,cache_rate,write_rate", PRICES
)
def test_reviewed_native_prices_keep_cache_partitions_and_provenance(
    provider, model, input_rate, output_rate, cache_rate, write_rate
):
    from datetime import date, timedelta

    from llm_preflight.pricing import apply_public_pricing, pricing_coverage_report

    priced = apply_public_pricing({"provider": provider, "model": model})
    assert priced["input_cost_per_million"] == input_rate
    assert priced["output_cost_per_million"] == output_rate
    assert priced.get("cached_input_cost_per_million") == cache_rate
    assert priced.get("cache_write_input_cost_per_million") == write_rate
    as_of = priced["pricing_metadata"]["as_of"]
    held_back = {
        "gpt-5.6-sol": "2026-12-19",
        "gpt-5.6-terra": "2026-12-19",
        "glm-5.3-flash": "2026-12-19",
        "glm-5.3-flashx": "2026-12-19",
        "MiniMax-M3.1-Flash": "2026-12-23",
        "MiniMax-M3": "2026-12-23",
        "MiniMax-M4": "2026-12-23",
        "MiniMax-M4-Highspeed": "2026-12-23",
        "kimi-k3.1-pro": "2026-12-29",
        "kimi-k3.1-pro-highspeed": "2026-12-29",
        "kimi-k3.2-flash": "2026-12-29",
        "claude-mythos-5-1": "2026-12-23",
    }
    assert as_of == held_back.get(model, "2026-12-22")
    assert priced["pricing_metadata"]["source_url"].startswith("https://")
    sample = {
        "input_tokens": 1000,
        "cached_input_tokens": 800 if cache_rate is not None else 0,
        "output_tokens": 100,
    }
    expected = (
        (200 * input_rate + 800 * cache_rate + 100 * output_rate) / 1e6
        if cache_rate is not None
        else (1000 * input_rate + 100 * output_rate) / 1e6
    )
    assert estimate_sample_cost(sample, priced) == pytest.approx(expected)
    if write_rate is not None:
        sample["cache_write_input_tokens"] = 100
        assert estimate_sample_cost(sample, priced) == pytest.approx(
            expected + 100 * (write_rate - input_rate) / 1e6
        )
    last_fresh_day = date.fromisoformat(as_of) + timedelta(days=30)
    assert (
        pricing_coverage_report(
            [priced], today=last_fresh_day, require_current_pricing=True
        )["enforcement_ok"]
        is True
    )
    assert (
        pricing_coverage_report(
            [priced],
            today=last_fresh_day + timedelta(days=1),
            require_current_pricing=True,
        )["enforcement_ok"]
        is False
    )


@pytest.mark.parametrize(
    "total_input,input_rate,cache_rate,output_rate",
    [(512000, 0.3, 0.06, 1.2), (512001, 0.6, 0.12, 2.4)],
)
def test_minimax_m3_full_request_context_tier(
    total_input, input_rate, cache_rate, output_rate
):
    from llm_preflight.plan import estimate_budget
    from llm_preflight.pricing import apply_public_pricing

    model = apply_public_pricing({"provider": "minimax", "model": "MiniMax-M3"})
    assert estimate_sample_cost(
        {
            "input_tokens": total_input,
            "cached_input_tokens": 1000,
            "output_tokens": 100,
        },
        model,
    ) == pytest.approx(
        ((total_input - 1000) * input_rate + 1000 * cache_rate + 100 * output_rate)
        / 1e6
    )
    budget = estimate_budget(
        {
            "prompt": "a" * (total_input - 300),
            "repetitions": 1,
            "warmups": 0,
            "request": {"max_output_tokens": 100, "retry": {"max_attempts": 1}},
        },
        [model],
    )
    assert budget["maximum_estimated_cost_usd"] == pytest.approx(
        (total_input * input_rate + 100 * output_rate) / 1e6
    )


@pytest.mark.parametrize(
    "provider,model,endpoint,key_env,limit_key",
    [case for case in NATIVE_CASES if case[0] != "cohere"],
)
@pytest.mark.parametrize("persisted", [False, True])
def test_native_public_prices_never_apply_to_another_deployment(
    provider, model, endpoint, key_env, limit_key, persisted
):
    from llm_preflight.pricing import apply_public_pricing

    config = {
        "provider": provider,
        "model": model,
        "base_url": "https://private.example.test/v1",
    }
    if persisted:
        config.update(
            input_cost_per_million=1,
            output_cost_per_million=1,
            pricing_metadata={"source": "official snapshot", "as_of": "2026-11-04"},
        )
    resolved = apply_public_pricing(config)
    assert resolved.get("input_cost_per_million") is None
    assert (
        estimate_sample_cost({"input_tokens": 1000, "output_tokens": 100}, resolved)
        is None
    )
    explicit = {
        **config,
        "input_cost_per_million": 3,
        "output_cost_per_million": 5,
        "pricing_metadata": {"source": "user override", "as_of": "2026-11-04"},
    }
    assert apply_public_pricing(explicit) == explicit


@pytest.mark.parametrize("cache_field", ["num_cached_tokens", "prompt_token_details"])
def test_mistral_documented_cache_usage_aliases(cache_field):
    client = create_client({"provider": "mistral", "model": "mistral-large-4"}, 10)
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 120,
        cache_field: 800
        if cache_field == "num_cached_tokens"
        else {"cached_tokens": 800},
    }
    _, normalized = client.parse_event({"choices": [], "usage": usage})
    assert normalized["cached_input_tokens"] == 800


@pytest.mark.parametrize("provider,model,endpoint,key_env,limit_key", NATIVE_CASES)
def test_native_null_usage_chunks_do_not_hide_later_usage(
    monkeypatch, provider, model, endpoint, key_env, limit_key
):
    monkeypatch.setenv(key_env, "fixture-key")
    events = events_for(provider, model)
    if provider != "cohere":
        events[0]["usage"] = None
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url",
        lambda *args, **kwargs: Stream(events),
    )
    sample = create_client({"provider": provider, "model": model}, 10).run(
        "hi", {"retry": {"max_attempts": 1}}
    )
    assert sample["ok"] is True
    assert sample["input_tokens"] == 1000


@pytest.mark.parametrize("provider,model,endpoint,key_env,limit_key", NATIVE_CASES)
def test_native_malformed_content_becomes_failure(
    monkeypatch, provider, model, endpoint, key_env, limit_key
):
    monkeypatch.setenv(key_env, "fixture-key")
    event = (
        {"type": "content-delta", "delta": {"message": {"content": {"text": 42}}}}
        if provider == "cohere"
        else {"choices": [{"delta": {"content": 42}}]}
    )
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url",
        lambda *args, **kwargs: Stream([event, *events_for(provider, model)[1:]]),
    )
    sample = create_client({"provider": provider, "model": model}, 10).run(
        "hi", {"retry": {"max_attempts": 1}}
    )
    assert sample["ok"] is False


def test_mistral_request_omits_undocumented_stream_options():
    body = create_client({"provider": "mistral", "model": "mistral-large-4"}, 10).body(
        "hi", {"max_output_tokens": 128}
    )
    assert "stream_options" not in body


@pytest.mark.parametrize(
    "provider,model,settings",
    [
        (
            "moonshot",
            "kimi-k3.1-pro",
            {"prompt_cache_options": {"mode": "implicit", "ttl": "1h"}},
        ),
        ("minimax", "MiniMax-M3", {"service_tier": "priority"}),
        ("openai", "gpt-6.1-terra", {"service_tier": "fast"}),
        ("openai", "gpt-6.1-terra", {"prompt_cache_retention": "12h"}),
        ("openai", "gpt-6.2-sol", {"service_tier": "fast"}),
        ("openai", "gpt-6.2-sol", {"prompt_cache_retention": "12h"}),
        ("openai", "gpt-6.3-astra", {"service_tier": "fast"}),
        ("openai", "gpt-6.3-astra", {"prompt_cache_retention": "12h"}),
        ("openai", "gpt-6.3-astra", {"prompt_cache_retention": "24h"}),
        ("openai", "gpt-6-cyber", {"prompt_cache_retention": "12h"}),
        ("openai", "gpt-5.6-luna", {"prompt_cache_retention": "12h"}),
        ("openai", "gpt-5.6-luna", {"service_tier": "priority"}),
        ("openai", "gpt-5.6-terra", {"prompt_cache_retention": "12h"}),
        ("openai", "gpt-5.6-terra", {"service_tier": "priority"}),
        ("openai", "gpt-5.6-sol", {"prompt_cache_retention": "12h"}),
        ("openai", "gpt-5.6-sol", {"service_tier": "priority"}),
        ("openai", "gpt-5.6-cyber", {"prompt_cache_retention": "12h"}),
        ("openai", "gpt-5.6-cyber", {"service_tier": "priority"}),
        ("anthropic", "claude-mythos-5-1", {"thinking": {"type": "disabled"}}),
        ("anthropic", "claude-mythos-5-1", {"tool_choice": {"type": "any"}}),
        ("anthropic", "claude-mythos-5-2", {"speed": "fast"}),
        ("anthropic", "claude-mythos-5-2", {"thinking": {"type": "disabled"}}),
        ("anthropic", "claude-mythos-5-2", {"tool_choice": {"type": "any"}}),
        (
            "anthropic",
            "claude-fable-5-1",
            {"thinking": {"type": "enabled", "budget_tokens": 100}},
        ),
        ("anthropic", "claude-fable-5-2", {"thinking": {"type": "disabled"}}),
        ("anthropic", "claude-fable-5-2", {"tool_choice": {"type": "any"}}),
        (
            "anthropic",
            "claude-fable-5-2",
            {"tool_choice": {"type": "tool", "name": "lookup"}},
        ),
        ("anthropic", "claude-fable-5-2", {"speed": "fast"}),
        ("anthropic", "claude-opus-5-6", {"thinking": {"type": "disabled"}}),
        ("anthropic", "claude-opus-5-6", {"tool_choice": {"type": "any"}}),
        (
            "anthropic",
            "claude-opus-5-6",
            {"tool_choice": {"type": "tool", "name": "lookup"}},
        ),
        ("anthropic", "claude-opus-5-6", {"temperature": 0.5}),
        ("anthropic", "claude-opus-5-6", {"top_p": 0.9}),
        ("anthropic", "claude-opus-5-6", {"top_k": 5}),
        ("anthropic", "claude-sonnet-5-6", {"thinking": {"type": "disabled"}}),
        ("anthropic", "claude-sonnet-5-6", {"tool_choice": {"type": "any"}}),
        (
            "anthropic",
            "claude-sonnet-5-6",
            {"tool_choice": {"type": "tool", "name": "lookup"}},
        ),
        ("anthropic", "claude-sonnet-5-6", {"temperature": 0.5}),
        ("anthropic", "claude-sonnet-5-6", {"top_p": 0.9}),
        ("anthropic", "claude-sonnet-5-6", {"top_k": 5}),
        ("anthropic", "claude-opus-5-5", {"speed": "fast"}),
        ("anthropic", "claude-opus-5", {"speed": "fast"}),
        ("anthropic", "claude-opus-4-8", {"speed": "fast"}),
        ("anthropic", "claude-fable-5-1", {"speed": "fast"}),
        ("anthropic", "claude-mythos-5-1", {"speed": "fast"}),
        ("anthropic", "claude-sonnet-5-5", {"speed": "fast"}),
        ("anthropic", "claude-fable-5-2", {"temperature": 0.5}),
        ("anthropic", "claude-fable-5-2", {"top_p": 0.9}),
        ("anthropic", "claude-fable-5-2", {"top_k": 5}),
        ("anthropic", "claude-mythos-5-2", {"temperature": 0.5}),
        ("anthropic", "claude-mythos-5-2", {"top_p": 0.9}),
        ("anthropic", "claude-mythos-5-2", {"top_k": 5}),
    ],
)
def test_unsupported_native_billing_and_reasoning_settings_are_refused_by_plan_and_transport(
    provider, model, settings
):
    from llm_preflight.plan import estimate_budget
    from llm_preflight.pricing import apply_public_pricing

    config = {"provider": provider, "model": model}
    options = {"max_output_tokens": 512, "provider_options": {provider: settings}}
    with pytest.raises(ValueError):
        create_client(config, 10).body("hi", options)
    with pytest.raises(ValueError):
        estimate_budget(
            {"prompt": "hi", "request": options}, [apply_public_pricing(config)]
        )


GPT_56_STANDARD_PRICED = [
    "gpt-5.6-luna",
    "gpt-5.6-terra",
    "gpt-5.6-sol",
    "gpt-5.6-cyber",
]


@pytest.mark.parametrize("model", GPT_56_STANDARD_PRICED)
@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"prompt_cache_retention": "30m"},
        {"service_tier": "default"},
        {"service_tier": "standard"},
        {"service_tier": "auto"},
    ],
)
def test_gpt_56_standard_billing_settings_are_accepted(model, settings):
    body = create_client({"provider": "openai", "model": model}, 10).body(
        "hi", {"provider_options": {"openai": settings}}
    )
    forwarded = {
        key: body[key]
        for key in ("prompt_cache_retention", "service_tier")
        if key in body
    }
    assert forwarded == settings


@pytest.mark.parametrize(
    "provider_options,message",
    [
        ({"all": {"service_tier": "priority"}}, "service-tier"),
        ({"service_tier": "priority"}, "service-tier"),
        ({"openai": {"service_tier": None}}, "service-tier"),
        ({"openai": {"service_tier": ["x"]}}, "service-tier"),
        ({"openai": {"service_tier": {"x": 1}}}, "service-tier"),
        ({"all": {"prompt_cache_retention": "12h"}}, "30m cache-write"),
        ({"prompt_cache_retention": "12h"}, "30m cache-write"),
        ({"openai": {"prompt_cache_retention": None}}, "30m cache-write"),
    ],
)
def test_gpt_56_billing_refusal_reads_every_options_form(provider_options, message):
    with pytest.raises(ValueError, match=f"GPT-5.6 preflight supports .*{message}"):
        validate_native_request_options(
            {"provider": "openai", "model": "gpt-5.6-sol"},
            {"provider_options": provider_options},
        )


@pytest.mark.parametrize("tier", [["x"], {"x": 1}])
def test_gpt_6_unhashable_service_tier_gets_the_normal_refusal(tier):
    with pytest.raises(ValueError, match="GPT-6 preflight supports standard"):
        validate_native_request_options(
            {"provider": "openai", "model": "gpt-6-sol"},
            {"provider_options": {"openai": {"service_tier": tier}}},
        )


def test_gpt_56_billing_refusal_adds_no_other_gpt_6_check(monkeypatch):
    model = {"provider": "openai", "model": "gpt-5.6-sol"}
    body = create_client(model, 10).body(
        "hi", {"provider_options": {"openai": {"user": "fixture-user"}}}
    )
    assert body["user"] == "fixture-user"

    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key")
    reply = {
        "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "ok"}]}
        ]
    }
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url",
        lambda *args, **kwargs: io.BytesIO(json.dumps(reply).encode()),
    )
    sample = create_client({**model, "adapter": "openai_responses"}, 10).run(
        "hi", {"retry": {"max_attempts": 1}}
    )
    assert sample["ok"] is True
    assert sample["response"] == "ok"


PRICED_OPENAI_MODELS = sorted(
    model for provider, model in PUBLIC_PRICING if provider == "openai"
)
OPENAI_ADAPTERS = [None, "openai_responses"]


@pytest.mark.parametrize("model", PRICED_OPENAI_MODELS)
@pytest.mark.parametrize("adapter", OPENAI_ADAPTERS)
@pytest.mark.parametrize("tier", ["priority", "flex"])
def test_priced_openai_models_refuse_a_non_standard_service_tier(model, adapter, tier):
    from llm_preflight.plan import estimate_budget
    from llm_preflight.pricing import apply_public_pricing

    config = {"provider": "openai", "model": model}
    if adapter:
        config["adapter"] = adapter
    options = {"provider_options": {"openai": {"service_tier": tier}}}
    with pytest.raises(ValueError, match="preflight supports standard service-tier"):
        create_client(config, 10).body("hi", options)
    with pytest.raises(ValueError, match="preflight supports standard service-tier"):
        estimate_budget(
            {"prompt": "hi", "request": options}, [apply_public_pricing(config)]
        )


@pytest.mark.parametrize("model", PRICED_OPENAI_MODELS)
@pytest.mark.parametrize("adapter", OPENAI_ADAPTERS)
@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"service_tier": "default"},
        {"service_tier": "standard"},
        {"service_tier": "auto"},
    ],
)
def test_priced_openai_models_accept_standard_service_tiers(model, adapter, settings):
    config = {"provider": "openai", "model": model}
    if adapter:
        config["adapter"] = adapter
    body = create_client(config, 10).body(
        "hi", {"provider_options": {"openai": settings}}
    )
    forwarded = {key: body[key] for key in ("service_tier",) if key in body}
    assert forwarded == settings


@pytest.mark.parametrize(
    "provider_options",
    [
        {"all": {"service_tier": "priority"}},
        {"service_tier": "priority"},
        {"openai": {"service_tier": None}},
        {"openai": {"service_tier": ["x"]}},
        {"openai": {"service_tier": {"x": 1}}},
        {"openai": {"service_tier": "ünknown"}},
        {"openai": {"service_tier": ""}},
    ],
)
@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"input_cost_per_million": 1.0, "output_cost_per_million": 2.0},
        {"base_url": "https://proxy.example.com/v1"},
    ],
)
def test_openai_service_tier_refusal_reads_every_options_form(provider_options, extra):
    with pytest.raises(ValueError, match=r"gpt-5.5 preflight supports standard"):
        validate_native_request_options(
            {"provider": "openai", "model": "gpt-5.5", **extra},
            {"provider_options": provider_options},
        )


def test_openai_service_tier_check_ignores_other_provider_sections():
    validate_native_request_options(
        {"provider": "openai", "model": "gpt-5.5"},
        {"provider_options": {"mistral": {"service_tier": "priority"}}},
    )


@pytest.mark.parametrize("section", ["openai", "all"])
def test_priced_openai_models_refuse_a_non_object_options_section(section):
    with pytest.raises(ValueError, match=f"provider_options.{section} must be"):
        validate_native_request_options(
            {"provider": "openai", "model": "gpt-5.5"},
            {"provider_options": {section: "priority"}},
        )


def test_older_priced_openai_models_keep_cache_retention():
    body = create_client({"provider": "openai", "model": "gpt-5.5"}, 10).body(
        "hi", {"provider_options": {"openai": {"prompt_cache_retention": "12h"}}}
    )
    assert body["prompt_cache_retention"] == "12h"


@pytest.mark.parametrize(
    "provider,model",
    [("openai", "gpt-5.6-sol-2026-01-01"), ("openai_compatible", "gpt-5.5")],
)
def test_unpriced_openai_routes_keep_a_non_standard_service_tier(provider, model):
    config = {
        "provider": provider,
        "model": model,
        "base_url": "https://proxy.example.com/v1",
    }
    body = create_client(config, 10).body(
        "hi", {"provider_options": {provider: {"service_tier": "priority"}}}
    )
    assert body["service_tier"] == "priority"


@pytest.mark.parametrize(
    "event",
    [
        {"type": "content-delta", "delta": {"message": "bad"}},
        {"type": "content-delta", "delta": {"message": {"content": "bad"}}},
        {"type": "message-end", "delta": {"finish_reason": "COMPLETE", "usage": "bad"}},
        {
            "type": "message-end",
            "delta": {"finish_reason": "COMPLETE", "usage": {"billed_units": "bad"}},
        },
    ],
)
def test_cohere_malformed_nested_stream_objects_fail_safely(monkeypatch, event):
    monkeypatch.setenv("COHERE_API_KEY", "fixture-key")
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url",
        lambda *args, **kwargs: Stream([event]),
    )
    sample = create_client(
        {"provider": "cohere", "model": "command-a-plus-05-2026"}, 10
    ).run("hi", {"retry": {"max_attempts": 1}})
    assert sample["ok"] is False


@pytest.mark.parametrize("provider,model,endpoint,key_env,limit_key", NATIVE_CASES)
def test_native_plan_refuses_an_incompatible_adapter(
    provider, model, endpoint, key_env, limit_key
):
    config = {"provider": provider, "model": model, "adapter": "openai_responses"}
    with pytest.raises(ValueError, match="adapter"):
        validate_native_request_options(config, {})
    with pytest.raises(ValueError, match="adapter"):
        create_client(config, 10)
    config["adapter"] = (
        "cohere_chat" if provider == "cohere" else "openai_compatible_chat"
    )
    validate_native_request_options(config, {})
    assert create_client(config, 10).body("hi", {})["model"] == model


@pytest.mark.parametrize(
    "provider,model",
    [
        ("qwen", "qwen3.8-max"),
        ("openai", "gpt-6.1-terra"),
        ("anthropic", "claude-mythos-5-1"),
        ("gemini", "gemini-4-argon"),
        ("deepseek", "deepseek-flash"),
    ],
)
def test_retained_native_snapshots_require_their_reviewed_public_deployment(
    provider, model
):
    from llm_preflight.pricing import apply_public_pricing

    config = {
        "provider": provider,
        "model": model,
        "base_url": "https://regional.example.test/v1",
    }
    assert apply_public_pricing(config).get("input_cost_per_million") is None
    explicit = {
        **config,
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
        "pricing_metadata": {"source": "user override", "as_of": "2026-11-04"},
    }
    assert apply_public_pricing(explicit) == explicit


@pytest.mark.parametrize(
    "model_id", ["deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"]
)
def test_deepseek_flash_alias_image_fixture_keeps_observed_identity_and_top_level_cache_usage(
    monkeypatch, model_id
):
    from pathlib import Path

    from llm_preflight.config import load_config
    from llm_preflight.plan import estimate_budget
    from llm_preflight.pricing import apply_public_pricing

    config = load_config(Path("examples/vision/gemini-image-to-text.json"))
    options = {
        **config["request"],
        "retry": {"max_attempts": 1},
        "_image_base_dir": config["_config_dir"],
    }
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-key")
    captured = []

    def transport(request, timeout):
        captured.append(json.loads(request.data))
        return Stream(
            [
                {
                    "model": "deepseek-v4.1-flash-1017",
                    "choices": [
                        {"delta": {"content": "billing"}, "finish_reason": "stop"}
                    ],
                },
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 1000,
                        "prompt_cache_hit_tokens": 800,
                        "prompt_cache_miss_tokens": 200,
                        "completion_tokens": 120,
                    },
                },
            ]
        )

    monkeypatch.setattr("llm_preflight.transport.open_public_url", transport)
    model = apply_public_pricing({"provider": "deepseek", "model": model_id})
    sample = create_client(model, 10).run("Read the order.", options)
    assert sample["ok"] is True
    assert sample["observed_model"] == "deepseek-v4.1-flash-1017"
    assert sample["cached_input_tokens"] == 800
    assert captured[0]["model"] == model_id
    assert captured[0]["messages"][-1]["content"][1]["type"] == "image_url"
    assert estimate_sample_cost(sample, model) == pytest.approx(0.0002088)
    assert (
        estimate_budget({"prompt": "Read the order.", "request": options}, [model])[
            "maximum_estimated_cost_usd"
        ]
        is None
    )


@pytest.mark.parametrize(
    ("model_id", "expected_cost"),
    [("claude-mythos-5-1", 0.00345), ("claude-mythos-5-2", None)],
)
@pytest.mark.parametrize(
    "failure", [None, "event-error", "truncated", "limit", "http403"]
)
def test_restricted_mythos_stream_preserves_cache_and_rejects_incomplete_evidence(
    monkeypatch, failure, model_id, expected_cost
):
    from llm_preflight.pricing import apply_public_pricing

    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture-key")
    events = [
        {
            "type": "message_start",
            "message": {
                "model": model_id,
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 800,
                    "cache_creation_input_tokens": 100,
                },
            },
        },
        {
            "type": "content_block_delta",
            "delta": {"type": "thinking_delta", "thinking": "private"},
        },
        {
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": "billing"},
        },
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": "max_tokens" if failure == "limit" else "end_turn"
            },
            "usage": {"output_tokens": 20},
        },
        {"type": "message_stop"},
    ]

    def transport(request, timeout):
        if failure == "http403":
            raise urllib.error.HTTPError(
                request.full_url,
                403,
                "verification required",
                {},
                io.BytesIO(b'{"error":"verification required"}'),
            )
        if failure == "event-error":
            return Stream(
                [
                    {
                        "type": "error",
                        "error": {
                            "type": "permission_error",
                            "message": "verification required",
                        },
                    }
                ]
            )
        return Stream(events[:-1] if failure == "truncated" else events)

    monkeypatch.setattr("llm_preflight.transport.open_public_url", transport)
    model = apply_public_pricing({"provider": "anthropic", "model": model_id})
    sample = create_client(model, 10).run("hi", {"retry": {"max_attempts": 1}})
    if failure:
        assert sample["ok"] is False
        # A reply stopped by the token limit was billed, so it keeps its cost.
        assert estimate_sample_cost(sample, model) == (
            pytest.approx(expected_cost)
            if failure == "limit" and expected_cost is not None
            else None
        )
    else:
        assert sample["ok"] is True
        assert sample["response"] == "billing"
        assert sample["observed_model"] == model_id
        assert sample["input_tokens"] == 1000
        assert sample["cached_input_tokens"] == 800
        assert sample["cache_write_input_tokens"] == 100
        assert estimate_sample_cost(sample, model) == (
            pytest.approx(expected_cost) if expected_cost is not None else None
        )


@pytest.mark.parametrize("model_id", ["claude-mythos-5-1"])
def test_anthropic_one_hour_cache_writes_make_the_cost_unavailable(
    monkeypatch, model_id
):
    from llm_preflight.pricing import apply_public_pricing

    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture-key")
    events = [
        {
            "type": "message_start",
            "message": {
                "model": model_id,
                "usage": {
                    "input_tokens": 0,
                    "cache_creation_input_tokens": 1000,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 0,
                        "ephemeral_1h_input_tokens": 1000,
                    },
                },
            },
        },
        {
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": "ok"},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {
                "input_tokens": 0,
                "cache_creation_input_tokens": 1000,
                "cache_read_input_tokens": 0,
                "output_tokens": 10,
            },
        },
        {"type": "message_stop"},
    ]
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url", lambda *a, **k: Stream(events)
    )
    model = apply_public_pricing({"provider": "anthropic", "model": model_id})
    sample = create_client(model, 10).run("hi", {"retry": {"max_attempts": 1}})
    assert sample["cache_write_input_tokens"] == 1000
    assert estimate_sample_cost(sample, model) is None
    owner = {**model, "pricing_metadata": {"source": "user override"}}
    owner["cache_write_input_cost_per_million"] = 16
    assert estimate_sample_cost(sample, owner) == pytest.approx(
        (1000 * 16 + 10 * model["output_cost_per_million"]) / 1e6
    )


def test_owner_rates_price_one_hour_writes_on_a_row_with_a_bundled_write_rate():
    from llm_preflight.pricing import resolve_pricing

    sample = {
        "input_tokens": 1000,
        "output_tokens": 0,
        "cache_write_input_tokens": 1000,
        "cache_write_1h": True,
    }
    base = {"provider": "anthropic", "model": "claude-mythos-5-1"}
    full = {
        **base,
        "input_cost_per_million": 10,
        "output_cost_per_million": 50,
        "cache_write_input_cost_per_million": 20,
    }
    owner = resolve_pricing([full])["models"][0]
    assert estimate_sample_cost(sample, owner) == pytest.approx(0.02)
    only_write = resolve_pricing([{**base, "cache_write_input_cost_per_million": 20}])[
        "models"
    ][0]
    assert estimate_sample_cost(sample, only_write) is None


def test_owner_write_rate_prices_one_hour_writes_on_a_row_without_a_bundled_rate():
    from llm_preflight.pricing import resolve_pricing

    model = resolve_pricing(
        [
            {
                "provider": "anthropic",
                "model": "claude-sonnet-5-5",
                "cache_write_input_cost_per_million": 4,
            }
        ]
    )["models"][0]
    sample = {
        "input_tokens": 1000,
        "output_tokens": 0,
        "cache_write_input_tokens": 1000,
        "cache_write_1h": True,
    }
    assert estimate_sample_cost(sample, model) == pytest.approx(0.004)


@pytest.mark.parametrize("speed", ["standard", None])
def test_standard_speed_is_accepted_for_mythos_5_2(speed):
    settings = {} if speed is None else {"speed": speed}
    options = {"max_output_tokens": 16, "provider_options": {"anthropic": settings}}
    model = {"provider": "anthropic", "model": "claude-mythos-5-2"}
    assert create_client(model, 10).body("hi", options)["model"] == model["model"]


@pytest.mark.parametrize("model", ["glm-5.3-flash", "glm-5.3-flashx"])
@pytest.mark.parametrize("failure", [None, "event-error", "truncated", "limit"])
def test_glm_flash_native_stream_has_explicit_completion_evidence(
    monkeypatch, model, failure
):
    monkeypatch.setenv("ZAI_API_KEY", "fixture-key")
    events = [
        {
            "choices": [
                {
                    "delta": {"content": "billing"},
                    "finish_reason": "length" if failure == "limit" else "stop",
                }
            ]
        }
    ]
    if failure == "event-error":
        events = [{"error": {"message": "fixture"}}]
    if failure == "truncated":
        events = [{"choices": [{"delta": {"content": "billing"}}]}]
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url",
        lambda *args, **kwargs: Stream(events),
    )
    sample = create_client({"provider": "zai", "model": model}, 10).run(
        "hi", {"retry": {"max_attempts": 1}}
    )
    assert sample["ok"] is (failure is None)


def test_mistral_native_reasoning_content_chunks_preserve_only_final_text(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "fixture-key")
    events = [
        {
            "model": "mistral-large-4-0",
            "choices": [
                {
                    "delta": {
                        "content": [
                            {
                                "type": "thinking",
                                "thinking": [
                                    {"type": "text", "text": "private reasoning"}
                                ],
                            }
                        ]
                    }
                }
            ],
        },
        {
            "choices": [
                {
                    "delta": {
                        "content": [
                            {"type": "text", "text": "bill"},
                            {"type": "text", "text": "ing"},
                        ]
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 120,
                "prompt_tokens_details": {"cached_tokens": 800},
                "completion_tokens_details": {"reasoning_tokens": 100},
            },
        },
    ]
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url",
        lambda *args, **kwargs: Stream(events),
    )
    sample = create_client({"provider": "mistral", "model": "mistral-large-4"}, 10).run(
        "hi", {"retry": {"max_attempts": 1}}
    )
    assert sample["ok"] is True
    assert sample["response"] == "billing"
    assert sample["observed_model"] == "mistral-large-4-0"
    assert sample["output_tokens"] == 120
    assert sample["cached_input_tokens"] == 800


@pytest.mark.parametrize(
    "chunk",
    [
        {"type": "text", "text": 42},
        {"type": "image_url", "image_url": "unexpected"},
        "bad",
    ],
)
def test_mistral_malformed_or_unsupported_content_chunks_fail(monkeypatch, chunk):
    monkeypatch.setenv("MISTRAL_API_KEY", "fixture-key")
    events = [{"choices": [{"delta": {"content": [chunk]}, "finish_reason": "stop"}]}]
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url",
        lambda *args, **kwargs: Stream(events),
    )
    assert (
        create_client({"provider": "mistral", "model": "mistral-large-4"}, 10).run(
            "hi", {"retry": {"max_attempts": 1}}
        )["ok"]
        is False
    )


def test_terra_responses_preserves_reviewed_request_settings():
    config = json.loads(Path("examples/gpt-6.1-terra.json").read_text())
    options = config["request"]
    options["provider_options"]["openai"].update(
        {"prompt_cache_retention": "30m", "service_tier": "default"}
    )
    body = create_client(config["models"][0], 10).body(config["prompt"], options)
    assert body["reasoning"] == {"effort": "low"}
    assert body["prompt_cache_retention"] == "30m"
    assert body["service_tier"] == "default"
    assert body["max_output_tokens"] == 4096
    assert body["store"] is False
    assert body["instructions"] == options["system_prompt"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("input", "replacement prompt"),
        ("instructions", "replacement system prompt"),
        ("store", True),
        ("background", True),
        ("tools", [{"type": "web_search"}]),
        ("reasoning_effort", "low"),
    ],
)
def test_terra_responses_refuses_unsupported_options_before_plan_or_request(
    field, value
):
    from llm_preflight.plan import dry_run_plan

    model = {
        "provider": "openai",
        "model": "gpt-6.1-terra",
        "adapter": "openai_responses",
    }
    request = {"provider_options": {"openai": {field: value}}}
    with pytest.raises(ValueError, match="Responses provider_options"):
        create_client(model, 10).body("billing", request)
    with pytest.raises(ValueError, match="Responses provider_options"):
        dry_run_plan({"prompt": "billing", "models": [model], "request": request})


@pytest.mark.parametrize(
    "model_id",
    ["gpt-6.1-terra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3-astra"],
)
@pytest.mark.parametrize(
    "patch,success",
    [
        ({}, True),
        ({"usage": None}, True),
        (
            {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
            },
            False,
        ),
        ({"status": "failed"}, False),
        ({"status": "in_progress"}, False),
        ({"status": None}, False),
        ({"error": {"code": "server_error"}}, False),
        ({"usage": []}, False),
        ({"usage": {"input_tokens_details": []}}, False),
        ({"output_text": ["billing"]}, False),
        ({"output_text": "", "output": ["billing"]}, False),
        (
            {
                "output_text": "",
                "output": [{"content": [{"type": "output_text", "text": 123}]}],
            },
            False,
        ),
        (
            {
                "output_text": "",
                "output": [
                    {
                        "type": "message",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "billing"}],
                    }
                ],
            },
            True,
        ),
    ],
)
def test_terra_responses_requires_complete_well_formed_evidence(
    monkeypatch, model_id, patch, success
):
    payload = {
        "status": "completed",
        "model": model_id,
        "output_text": "billing",
        "usage": {"input_tokens": 30, "output_tokens": 2},
        **patch,
    }

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, *args):
            return json.dumps(payload).encode()

    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key")
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url", lambda *args, **kwargs: Response()
    )
    sample = create_client(
        {"provider": "openai", "model": model_id, "adapter": "openai_responses"},
        10,
    ).run("billing", {"retry": {"max_attempts": 1}})
    assert sample["ok"] is success, sample
    if success:
        assert sample["response"] == "billing"
        assert sample["input_tokens"] == (payload.get("usage") or {}).get(
            "input_tokens"
        )
    else:
        assert sample["error"]


@pytest.mark.parametrize(
    "model,allowed",
    [
        ("MiniMax-M3", True),
        ("MiniMax-M3.1-Flash", False),
        ("MiniMax-M4", False),
        ("MiniMax-M4-Highspeed", False),
    ],
)
def test_minimax_disabled_reasoning_support_is_model_specific(model, allowed):
    from llm_preflight.plan import estimate_budget

    config = {"provider": "minimax", "model": model}
    request = {"provider_options": {"minimax": {"thinking": {"type": "disabled"}}}}
    if allowed:
        body = create_client(config, 10).body("billing", request)
        assert body["thinking"] == {"type": "disabled"}
        assert (
            estimate_budget(
                {"prompt": "billing", "models": [config], "request": request}
            )["possible_requests"]
            > 0
        )
    else:
        with pytest.raises(ValueError, match="thinking type"):
            create_client(config, 10).body("billing", request)
        with pytest.raises(ValueError, match="thinking type"):
            estimate_budget(
                {"prompt": "billing", "models": [config], "request": request}
            )


@pytest.mark.parametrize("options", [{}, {"thinking": {"type": "adaptive"}}])
def test_minimax_m4_accepts_omitted_or_adaptive_thinking(options):
    body = create_client({"provider": "minimax", "model": "MiniMax-M4"}, 10).body(
        "billing", {"provider_options": {"minimax": options}}
    )
    assert body.get("thinking") == options.get("thinking")
    assert body["reasoning_split"] is True


@pytest.mark.parametrize(
    "options,message",
    [
        ({"reasoning_split": False}, "reasoning_split"),
        ({"thinking": "adaptive"}, "thinking type"),
    ],
)
@pytest.mark.parametrize("model", ["MiniMax-M4", "MiniMax-M4-Highspeed"])
def test_minimax_m4_refuses_unsupported_reasoning_settings(model, options, message):
    client = create_client({"provider": "minimax", "model": model}, 10)
    with pytest.raises(ValueError, match=message):
        client.body("billing", {"provider_options": {"minimax": options}})


@pytest.mark.parametrize("model", ["claude-fable-5-1", "claude-mythos-5-1"])
def test_fable_5_1_refuses_the_sampling_values_the_docs_reject(model):
    options = {"provider_options": {"anthropic": {"top_p": 0.9}}}
    with pytest.raises(ValueError, match=r"top_p: it takes 0.99"):
        validate_native_request_options(
            {"provider": "anthropic", "model": model}, options
        )


@pytest.mark.parametrize(
    "settings",
    [{}, {"speed": "standard"}, {"speed": "standard", "inference_geo": "us"}],
)
def test_anthropic_standard_speed_is_accepted_and_forwarded(settings):
    config = {"provider": "anthropic", "model": "claude-opus-5-5"}
    options = {"max_output_tokens": 512, "provider_options": {"anthropic": settings}}
    validate_native_request_options(config, options)
    body = create_client(config, 10).body("hi", options)
    if "speed" in settings:
        assert body["speed"] == "standard"


@pytest.mark.parametrize(
    "provider_options,refused",
    [
        ({"all": {"speed": "fast"}}, True),
        ({"speed": "fast"}, True),
        ({"all": {"speed": "fast"}, "anthropic": {"speed": "standard"}}, False),
    ],
)
def test_anthropic_speed_refusal_reads_all_and_flat_provider_options(
    provider_options, refused
):
    config = {"provider": "anthropic", "model": "claude-opus-5-5"}
    options = {"max_output_tokens": 512, "provider_options": provider_options}
    if refused:
        with pytest.raises(ValueError, match="standard-speed"):
            validate_native_request_options(config, options)
    else:
        validate_native_request_options(config, options)


def test_speed_refusal_is_anthropic_only():
    config = {
        "provider": "openai_compatible",
        "model": "m",
        "base_url": "https://x.example/v1",
    }
    options = {"max_output_tokens": 512, "provider_options": {"speed": "fast"}}
    validate_native_request_options(config, options)
    assert create_client(config, 10).body("hi", options)["speed"] == "fast"


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"thinking": {"type": "adaptive"}},
        {"tool_choice": {"type": "auto"}},
        {"tool_choice": {"type": "none"}},
    ],
)
def test_fable_5_2_accepts_adaptive_thinking_and_non_forcing_tool_choice(settings):
    config = {"provider": "anthropic", "model": "claude-fable-5-2"}
    options = {"max_output_tokens": 512, "provider_options": {"anthropic": settings}}
    validate_native_request_options(config, options)
    assert create_client(config, 10).body("hi", options)["model"] == "claude-fable-5-2"


@pytest.mark.parametrize("section", ["anthropic", "all"])
def test_non_object_provider_options_section_is_refused_not_a_traceback(section):
    config = {"provider": "anthropic", "model": "claude-opus-5-5"}
    options = {"provider_options": {section: None}}
    with pytest.raises(ValueError, match="must be an object"):
        validate_native_request_options(config, options)


def _geo_events(usage_geo=None):
    start_usage = {"input_tokens": 1000, "output_tokens": 1}
    if usage_geo is not None:
        start_usage["inference_geo"] = usage_geo
    return [
        {
            "type": "message_start",
            "message": {"model": "claude-fable-5-2", "usage": start_usage},
        },
        {
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": "ok"},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 10},
        },
        {"type": "message_stop"},
    ]


def _geo_run(monkeypatch, events, options=None):
    from llm_preflight.pricing import apply_public_pricing

    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture-key")
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url", lambda *a, **k: Stream(events)
    )
    model = apply_public_pricing({"provider": "anthropic", "model": "claude-fable-5-2"})
    request = {"retry": {"max_attempts": 1}, **(options or {})}
    return create_client(model, 10).run("hi", request), model


def _geo_budget(model_id, geo):
    from llm_preflight.plan import estimate_budget

    options = {"max_output_tokens": 100}
    if geo is not None:
        options["provider_options"] = {"anthropic": {"inference_geo": geo}}
    return estimate_budget(
        {
            "prompt": "hello",
            "models": [{"provider": "anthropic", "model": model_id}],
            "repetitions": 1,
            "warmups": 0,
            "request": options,
        }
    )["estimated_cost_usd"]


def _public_model(model_id):
    from llm_preflight.pricing import apply_public_pricing

    return apply_public_pricing({"provider": "anthropic", "model": model_id})


def test_us_inference_geo_prices_every_token_category_on_fable_5_2():
    model = _public_model("claude-fable-5-2")
    sample = {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 100}
    standard = estimate_sample_cost(sample, model)
    assert estimate_sample_cost({**sample, "inference_geo": "us"}, model) == (
        pytest.approx(standard * 1.1)
    )


NO_GEO = ["claude-haiku-4-5-20251001", "claude-opus-4-5-20251101"]


@pytest.mark.parametrize(
    "model_id",
    sorted(m for p, m in PUBLIC_PRICING if p == "anthropic" and m not in NO_GEO),
)
def test_us_inference_geo_raises_the_plan_estimate_on_every_supporting_anthropic_row(
    model_id,
):
    standard = _geo_budget(model_id, None)
    assert standard
    assert _geo_budget(model_id, "us") == pytest.approx(standard * 1.1)


@pytest.mark.parametrize("model_id", NO_GEO)
@pytest.mark.parametrize("geo", ["us", "global"])
def test_models_without_inference_geo_refuse_it_at_plan_time(model_id, geo):
    with pytest.raises(ValueError, match=f"{model_id} does not support inference_geo"):
        _geo_budget(model_id, geo)
    assert _geo_budget(model_id, None)


def test_reported_not_available_wins_over_a_requested_us_geo(monkeypatch):
    options = {"provider_options": {"anthropic": {"inference_geo": "us"}}}
    sample, model = _geo_run(
        monkeypatch, _geo_events(usage_geo="not_available"), options
    )
    assert "inference_geo" not in sample
    assert estimate_sample_cost(sample, model) is not None


def test_us_inference_geo_applies_to_the_haiku_5_5_long_context_tier():
    model = _public_model("claude-haiku-5-5")
    sample = {"input_tokens": 150_000, "output_tokens": 100}
    standard = estimate_sample_cost(sample, model)
    assert standard is not None
    assert estimate_sample_cost({**sample, "inference_geo": "us"}, model) == (
        pytest.approx(standard * 1.1)
    )


@pytest.mark.parametrize("geo", [None, "global"])
def test_global_or_absent_inference_geo_keeps_the_standard_cost(geo):
    model = _public_model("claude-fable-5-2")
    sample = {"input_tokens": 1000, "output_tokens": 100}
    extra = {} if geo is None else {"inference_geo": geo}
    assert estimate_sample_cost({**sample, **extra}, model) == estimate_sample_cost(
        sample, model
    )
    assert _geo_budget("claude-fable-5-2", geo) == _geo_budget("claude-fable-5-2", None)


def test_response_reported_us_geo_prices_a_sample_with_no_request_option(monkeypatch):
    sample, model = _geo_run(monkeypatch, _geo_events(usage_geo="us"))
    assert sample["inference_geo"] == "us"
    plain = {k: v for k, v in sample.items() if k != "inference_geo"}
    assert estimate_sample_cost(sample, model) == pytest.approx(
        estimate_sample_cost(plain, model) * 1.1
    )


def test_request_us_geo_prices_a_sample_when_the_response_omits_the_field(
    monkeypatch,
):
    options = {"provider_options": {"anthropic": {"inference_geo": "us"}}}
    sample, _ = _geo_run(monkeypatch, _geo_events(), options)
    assert sample["inference_geo"] == "us"


def test_reported_inference_geo_survives_the_later_usage_event(monkeypatch):
    sample, _ = _geo_run(monkeypatch, _geo_events(usage_geo="us"))
    assert sample["output_tokens"] == 10
    assert sample["inference_geo"] == "us"


def test_unknown_inference_geo_leaves_the_cost_unknown():
    from llm_preflight.pricing import sample_cost_evidence

    model = _public_model("claude-fable-5-2")
    sample = {"input_tokens": 10, "output_tokens": 10, "inference_geo": "eu"}
    assert sample_cost_evidence(sample, model) == (None, False, True)
    assert _geo_budget("claude-fable-5-2", "eu") is None


def test_owner_rates_are_not_multiplied_by_inference_geo():
    from llm_preflight.pricing import resolve_pricing

    model = resolve_pricing(
        [
            {
                "provider": "anthropic",
                "model": "claude-fable-5-2",
                "input_cost_per_million": 10,
                "output_cost_per_million": 50,
            }
        ]
    )["models"][0]
    sample = {"input_tokens": 1000, "output_tokens": 100, "inference_geo": "us"}
    assert estimate_sample_cost(sample, model) == pytest.approx(0.015)


@pytest.mark.parametrize("reported", ["not_available", "", "x" * 5000, "u\x00s"])
def test_unusable_or_not_available_reported_geo_keeps_the_standard_cost(
    monkeypatch, reported
):
    sample, model = _geo_run(monkeypatch, _geo_events(usage_geo=reported))
    assert "inference_geo" not in sample
    assert estimate_sample_cost(sample, model) is not None


def test_default_run_sample_has_no_inference_geo_key(monkeypatch):
    sample, _ = _geo_run(monkeypatch, _geo_events())
    assert "inference_geo" not in sample


@pytest.mark.parametrize("adapter", [None, "openai_compatible_chat"])
@pytest.mark.parametrize("field", ["model", "messages", "stream", "stream_options"])
def test_gpt_6_3_chat_provider_options_cannot_replace_planned_identity(adapter, field):
    config = {"provider": "openai", "model": "gpt-6.3-astra"}
    if adapter:
        config["adapter"] = adapter
    options = {"provider_options": {"openai": {field: "override"}}}
    with pytest.raises(ValueError, match="cannot override"):
        validate_native_request_options(config, options)


NATIVE_TEXT_PROVIDERS = [
    "moonshot",
    "minimax",
    "mistral",
    "meta",
    "cohere",
    "foundry",
    "bedrock",
]
FUNCTIONS = [{"name": "lookup", "parameters": {"type": "object"}}]


def native_model(provider):
    model = {"provider": provider, "model": "fixture-model"}
    if provider == "foundry":
        model["base_url"] = "https://fixture.services.ai.azure.com/openai/v1"
    if provider == "bedrock":
        model["base_url"] = "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1"
    return model


def refusal(model, provider_options):
    with pytest.raises(ValueError) as raised:
        validate_native_request_options(model, {"provider_options": provider_options})
    return str(raised.value)


@pytest.mark.parametrize("provider", NATIVE_TEXT_PROVIDERS)
@pytest.mark.parametrize("form", ["flat", "all", "provider"])
def test_native_text_routes_refuse_functions_like_tools(provider, form):
    def options(key):
        settings = {key: FUNCTIONS}
        if form == "flat":
            return settings
        return {provider if form == "provider" else form: settings}

    model = native_model(provider)
    assert refusal(model, options("functions")) == refusal(model, options("tools"))


@pytest.mark.parametrize("provider", NATIVE_TEXT_PROVIDERS)
@pytest.mark.parametrize("value", [[], None])
def test_native_text_routes_refuse_functions_by_presence(provider, value):
    message = refusal(native_model(provider), {"functions": value})
    assert message == "native text preflight does not execute tools or hosted retrieval"


@pytest.mark.parametrize(
    "key, value",
    [("functions", FUNCTIONS), ("enable_search", True)],
)
@pytest.mark.parametrize("provider", NATIVE_TEXT_PROVIDERS)
def test_native_text_routes_refuse_hosted_settings_before_any_request(
    monkeypatch, provider, key, value
):
    sent = []
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url",
        lambda request, timeout: sent.append(request),
    )
    monkeypatch.setenv("FIXTURE_KEY", "fixture-key")
    options = {"provider_options": {key: value}}
    model = native_model(provider)
    model["api_key_env"] = "FIXTURE_KEY"  # pragma: allowlist secret
    sample = create_client(model, 10).run("hi", options)
    assert sample["ok"] is False
    assert "does not execute tools" in sample["error"]
    assert sent == []


def test_native_text_routes_ignore_functions_in_another_section():
    options = {"provider_options": {"openai": {"functions": FUNCTIONS}}}
    validate_native_request_options(native_model("mistral"), options)


HOSTED_SEARCH_SETTINGS = {
    "web_search_options": {},
    "search_parameters": {"mode": "on"},
    "enable_search": True,
    "plugins": [{"id": "web"}],
    "mcp_servers": [{"url": "https://mcp.example.com"}],
    "data_sources": [{"type": "azure_search"}],
}
HOSTED_REFUSAL = "native text preflight does not execute tools or hosted retrieval"


@pytest.mark.parametrize("provider", NATIVE_TEXT_PROVIDERS)
@pytest.mark.parametrize("key", HOSTED_SEARCH_SETTINGS)
@pytest.mark.parametrize("form", ["flat", "all", "provider"])
def test_native_text_routes_refuse_hosted_search_like_tools(provider, key, form):
    settings = {key: HOSTED_SEARCH_SETTINGS[key]}
    if form != "flat":
        settings = {provider if form == "provider" else form: settings}
    assert refusal(native_model(provider), settings) == HOSTED_REFUSAL


@pytest.mark.parametrize("provider", NATIVE_TEXT_PROVIDERS)
@pytest.mark.parametrize(
    "key, value",
    [
        ("enable_search", False),
        ("search_parameters", {"mode": "off"}),
        ("plugins", []),
        ("mcp_servers", []),
        ("data_sources", []),
        ("web_search_options", None),
    ],
)
def test_native_text_routes_refuse_switched_off_search(provider, key, value):
    assert refusal(native_model(provider), {key: value}) == HOSTED_REFUSAL


@pytest.mark.parametrize("value", [True, False])
def test_native_text_routes_refuse_hosted_search_with_a_cost_limit(value):
    model = {
        "provider": "mistral",
        "model": "mistral-large-4",
        "max_estimated_cost_usd": 100,
    }
    config = {
        "models": [model],
        "max_estimated_cost_usd": 100,
        "request": {"provider_options": {"enable_search": value}},
        "prompt": "hi",
    }
    with pytest.raises(ValueError) as raised:
        check_budget(config)
    assert str(raised.value) == HOSTED_REFUSAL


def test_native_text_routes_ignore_hosted_search_in_another_section():
    options = {"provider_options": {"qwen": {"enable_search": True}}}
    validate_native_request_options(native_model("mistral"), options)
