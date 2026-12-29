import hashlib
import http.client
import io
import json
import re
import urllib.error

import pytest

from llm_preflight.client import (
    MAX_RESPONSE_BYTES,
    AnthropicClient,
    GeminiClient,
    OpenAICompatibleClient,
    OpenAIResponsesClient,
    _dearer_write_family,
    _retry_delay,
    create_client,
    retry_config,
    unpriced_tier_settings,
    validate_native_request_options,
)
from llm_preflight.config import load_prepared_config
from llm_preflight.providers import PROVIDER_DEFAULTS, unsupported_provider
from llm_preflight.runner import run_benchmark


def test_openai_responses_adapter_uses_minimal_safe_probe_request():
    client = create_client(
        {"provider": "openai", "model": "gpt-test", "adapter": "openai_responses"},
        10,
    )

    assert isinstance(client, OpenAIResponsesClient)
    assert client.endpoint() == "https://api.openai.com/v1/responses"
    assert client.body("Reply with OK.", {"max_output_tokens": 32}) == {
        "model": "gpt-test",
        "input": "Reply with OK.",
        "max_output_tokens": 32,
        "store": False,
    }


def test_openai_responses_adapter_preserves_system_prompt_for_contract_checks():
    client = create_client(
        {"provider": "openai", "model": "gpt-test", "adapter": "openai_responses"},
        10,
    )

    body = client.body(
        "A customer was charged twice. Route the ticket.",
        {
            "system_prompt": "Return only the support queue label.",
            "max_output_tokens": 128,
        },
    )

    assert body["input"] == "A customer was charged twice. Route the ticket."
    assert body["instructions"] == "Return only the support queue label."


@pytest.fixture(autouse=True)
def _resolve_provider_hosts_to_a_public_address(monkeypatch):
    """Keep unit fixtures independent from the machine's DNS configuration."""
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )
    monkeypatch.setattr(
        "llm_preflight.client.open_public_url",
        lambda request, timeout: urllib.request.urlopen(request, timeout),
    )


def test_factory_applies_openai_defaults():
    client = create_client({"provider": "openai", "model": "model-a"}, 10)
    assert isinstance(client, OpenAICompatibleClient)
    assert client.model["base_url"] == "https://api.openai.com/v1"
    assert client.model["api_key_env"] == "OPENAI_API_KEY"
    body = client.body("hello", {"max_output_tokens": 1})
    assert body["max_completion_tokens"] == 1
    assert "max_tokens" not in body


@pytest.mark.parametrize(
    "provider", ["openai", "gemini", "openrouter", "xai", "deepseek", "qwen"]
)
def test_non_anthropic_clients_apply_the_safe_default_output_limit(provider):
    client = create_client({"provider": provider, "model": "model-a"}, 10)

    body = client.body("hello", {})

    if provider == "gemini":
        assert body["generationConfig"]["maxOutputTokens"] == 256
    else:
        parameter = client.model.get("max_tokens_parameter", "max_tokens")
        assert body[parameter] == 256


_PLAIN_HTTP_ROUTE = {
    "provider": "openai_compatible",
    "model": "m",
    "base_url": "http://api.example.test/v1",
}


def _offline_public_route(monkeypatch, sent):
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *_a, **_k: [(2, 1, 6, "", ("93.184.216.34", 80))],
    )

    def fake_open(request, timeout):
        sent.append(request)
        raise urllib.error.URLError("offline")

    monkeypatch.setattr("llm_preflight.client.open_public_url", fake_open)


def test_http_base_url_with_api_key_is_refused_naming_the_field():
    with pytest.raises(ValueError, match=r"https.*api_key_env"):
        create_client({**_PLAIN_HTTP_ROUTE, "api_key_env": "CUSTOM_KEY"}, 10)


def test_http_base_url_with_credential_header_is_refused_naming_the_header():
    model = {**_PLAIN_HTTP_ROUTE, "headers": {"X-Api-Key": "fake"}}
    with pytest.raises(ValueError, match=r"https.*headers.X-Api-Key"):
        create_client(model, 10)


def test_http_base_url_without_credential_still_runs(monkeypatch):
    sent = []
    _offline_public_route(monkeypatch, sent)
    client = create_client({**_PLAIN_HTTP_ROUTE, "headers": {"X-Trace": "1"}}, 10)
    client.run("hi", {"retry": {"max_attempts": 1}})
    assert sent[0].full_url == "http://api.example.test/v1/chat/completions"
    assert "Authorization" not in dict(sent[0].header_items())


def test_https_base_url_with_api_key_still_sends_the_key(monkeypatch):
    monkeypatch.setenv("CUSTOM_KEY", "fake-key")
    sent = []
    _offline_public_route(monkeypatch, sent)
    model = {
        **_PLAIN_HTTP_ROUTE,
        "base_url": "https://api.example.test/v1",
        "api_key_env": "CUSTOM_KEY",
    }
    create_client(model, 10).run("hi", {"retry": {"max_attempts": 1}})
    assert dict(sent[0].header_items())["Authorization"] == "Bearer fake-key"


def test_runtime_url_validation_failure_becomes_a_normal_api_failure(monkeypatch):
    client = OpenAICompatibleClient(
        {
            "provider": "openai_compatible",
            "model": "broken",
            "base_url": "https://api.example.test/v1",
        },
        10,
    )
    monkeypatch.setattr(
        "llm_preflight.client.require_http_url",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ValueError("URL host could not be resolved: 'api.example.test'")
        ),
    )

    result = client.run("Reply with ok.", {"retry": {"max_attempts": 1}})

    assert result["ok"] is False
    assert result["failure_category"] == "provider_error"


@pytest.mark.parametrize(
    "model",
    [
        "gpt-5.5",
        "gpt-5.6-luna",
        "gpt-5.6-terra",
        "gpt-5.6-sol",
        "gpt-6-astra",
        "gpt-6.1-sol",
        "gpt-6.1-terra",
        "gpt-6.2-astra",
        "gpt-6.2-sol",
        "gpt-6.3-astra",
        "gpt-6-sol",
        "gpt-6-luna",
    ],
)
def test_current_gpt_models_omit_unsupported_temperature(model):
    client = create_client({"provider": "openai", "model": model}, 10)
    body = client.body("hello", {"temperature": 0, "max_output_tokens": 16})
    assert "temperature" not in body

    older = create_client({"provider": "openai", "model": "gpt-5.4-mini"}, 10)
    assert older.body("hello", {"temperature": 0})["temperature"] == 0


@pytest.mark.parametrize(
    "model_id,expected_cost", [("gpt-6.1-sol", 0.00073), ("gpt-6.1-terra", 0.000365)]
)
@pytest.mark.parametrize("adapter", ["openai_compatible_chat", "openai_responses"])
def test_gpt_6_1_protocol_preserves_cache_reads_and_writes(
    monkeypatch, adapter, model_id, expected_cost
):
    captured = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            event = {
                "choices": [{"delta": {"content": "billing"}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 1000,
                    "prompt_tokens_details": {
                        "cached_tokens": 800,
                        "cache_write_tokens": 100,
                    },
                    "completion_tokens": 20,
                },
            }
            return iter([f"data: {json.dumps(event)}\n".encode()])

        def read(self, *args):
            return json.dumps(
                {
                    "status": "completed",
                    "output": [
                        {"content": [{"type": "output_text", "text": "billing"}]}
                    ],
                    "usage": {
                        "input_tokens": 1000,
                        "input_tokens_details": {
                            "cached_tokens": 800,
                            "cache_write_tokens": 100,
                        },
                        "output_tokens": 20,
                    },
                }
            ).encode()

    def transport(request, timeout):
        captured.append(json.loads(request.data))
        return Response()

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", transport)
    client = create_client(
        {"provider": "openai", "model": model_id, "adapter": adapter}, 10
    )

    sample = client.run(
        "I was charged twice.",
        {
            "temperature": 0,
            "system_prompt": "Return only the queue label.",
            "max_output_tokens": 512,
            "retry": {"max_attempts": 1},
        },
    )

    assert sample["ok"] is True
    assert sample["response"] == "billing"
    assert sample["input_tokens"] == 1000
    assert sample["cached_input_tokens"] == 800
    assert sample["cache_write_input_tokens"] == 100
    assert sample["output_tokens"] == 20
    assert captured[0]["model"] == model_id
    assert "temperature" not in captured[0]

    from llm_preflight.metrics import summarize
    from llm_preflight.pricing import apply_public_pricing

    summary = summarize([sample], apply_public_pricing(client.model))
    assert summary["cache_write_input_tokens"] == 100
    assert summary["estimated_cost_usd"] == pytest.approx(expected_cost)


def test_glm_5_3_native_stream_preserves_usage_and_ignores_reasoning_text(monkeypatch):
    from llm_preflight.metrics import summarize
    from llm_preflight.pricing import apply_public_pricing

    captured = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            events = [
                {"choices": [{"delta": {"reasoning_content": "private reasoning"}}]},
                {
                    "choices": [
                        {"delta": {"content": "billing"}, "finish_reason": "stop"}
                    ]
                },
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 1000,
                        "prompt_tokens_details": {"cached_tokens": 800},
                        "completion_tokens": 100,
                    },
                },
            ]
            return iter(
                [f"data: {json.dumps(e)}\n".encode() for e in events]
                + [b"data: [DONE]\n"]
            )

    def transport(request, timeout):
        captured.append(request)
        return Response()

    monkeypatch.setenv("ZAI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", transport)
    client = create_client({"provider": "zai", "model": "glm-5.3"}, 10)
    sample = client.run(
        "Charged twice",
        {
            "temperature": 0,
            "max_output_tokens": 512,
            "system_prompt": "Return the queue",
            "provider_options": {"zai": {"reasoning_effort": "low"}},
        },
    )
    assert sample["ok"] is True
    assert sample["response"] == "billing"
    assert sample["input_tokens"] == 1000
    assert sample["cached_input_tokens"] == 800
    assert sample["output_tokens"] == 100
    assert captured[0].full_url == "https://api.z.ai/api/paas/v4/chat/completions"
    assert captured[0].get_header("Authorization") == "Bearer test"
    body = json.loads(captured[0].data)
    assert body["model"] == "glm-5.3"
    assert body["max_tokens"] == 512
    assert body["temperature"] == 0
    assert body["reasoning_effort"] == "low"
    assert body["messages"][0] == {"role": "system", "content": "Return the queue"}
    assert "stream_options" not in body
    assert summarize([sample], apply_public_pricing(client.model))[
        "estimated_cost_usd"
    ] == pytest.approx(0.000928)


@pytest.mark.parametrize(
    "provider_options",
    [
        {"thinking": {"type": "disabled"}},
        {"reasoning_effort": "none"},
        {"reasoning_effort": "medium"},
    ],
)
def test_glm_5_3_rejects_unsupported_reasoning_before_transport(
    monkeypatch, provider_options
):
    def unexpected_transport(*args, **kwargs):
        pytest.fail("invalid GLM reasoning must fail before transport")

    monkeypatch.setenv("ZAI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", unexpected_transport)
    client = create_client({"provider": "zai", "model": "glm-5.3"}, 10)
    sample = client.run(
        "hello",
        {"retry": {"max_attempts": 1}, "provider_options": {"zai": provider_options}},
    )
    assert sample["ok"] is False
    assert "reasoning" in sample["error"]


def test_glm_5_3_rejects_image_input():
    client = create_client({"provider": "zai", "model": "glm-5.3"}, 10)
    with pytest.raises(ValueError, match="text-only"):
        client.body("hello", {"input_images": [{"path": "does-not-exist.png"}]})


def test_model_can_explicitly_override_temperature_support():
    unsupported = create_client(
        {
            "provider": "openai",
            "model": "custom-no-temp",
            "capabilities": {"temperature": False},
        },
        10,
    )
    assert "temperature" not in unsupported.body("hello", {"temperature": 0.5})

    supported = create_client(
        {"provider": "openai", "model": "gpt-5.5", "supports_temperature": True},
        10,
    )
    assert supported.body("hello", {"temperature": 0.5})["temperature"] == 0.5


def test_deepseek_uses_the_openai_compatible_chat_adapter():
    client = create_client({"provider": "deepseek", "model": "deepseek-flash"}, 10)

    assert isinstance(client, OpenAICompatibleClient)
    assert client.model["base_url"] == "https://api.deepseek.com/v1"
    assert client.model["api_key_env"] == "DEEPSEEK_API_KEY"
    assert client.endpoint() == "https://api.deepseek.com/v1/chat/completions"


def test_qwen_uses_the_model_studio_compatible_chat_adapter():
    client = create_client({"provider": "qwen", "model": "qwen3.8-max"}, 10)

    assert isinstance(client, OpenAICompatibleClient)
    assert client.model["base_url"] == (
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
    )
    assert client.model["api_key_env"] == "DASHSCOPE_API_KEY"


@pytest.mark.parametrize(
    "model", ["qwen4-max", "qwen3.8-max", "qwen3.8-max-0902", "qwen3.8-flash"]
)
@pytest.mark.parametrize("limit", [None, 1, 4096])
def test_native_qwen_3_8_caps_reasoning_and_answer_tokens_together(model, limit):
    client = create_client({"provider": "qwen", "model": model}, 10)
    options = {
        "provider_options": {
            "qwen": {"enable_thinking": True, "reasoning_effort": "low"}
        }
    }
    if limit is not None:
        options["max_output_tokens"] = limit

    body = client.body("Reply with ok", options)

    assert body["max_completion_tokens"] == (256 if limit is None else limit)
    assert "max_tokens" not in body
    assert body["enable_thinking"] is True
    assert body["reasoning_effort"] == "low"


def test_native_qwen_4_max_budget_bound_follows_the_combined_limit():
    from llm_preflight.plan import check_budget

    def estimate(limit):
        config = {
            "prompt": "Reply with ok",
            "models": [{"provider": "qwen", "model": "qwen4-max"}],
            "request": {"max_output_tokens": limit},
            "repetitions": 1,
            "warmups": 0,
        }
        body = create_client(config["models"][0], 10).body("ok", config["request"])
        assert body["max_completion_tokens"] == limit
        return check_budget(config)["estimated_cost_usd"]

    assert estimate(4096) - estimate(128) == pytest.approx((4096 - 128) * 4.5 / 1e6)


@pytest.mark.parametrize(
    "provider,model,key,endpoint,options,parameter,cached_price,cost",
    [
        (
            "zai",
            "glm-5.3",
            "ZAI_API_KEY",
            "https://api.z.ai/api/paas/v4/chat/completions",
            {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
            "max_tokens",
            0.26,
            0.001016,
        ),
        (
            "deepseek",
            "deepseek-flash",
            "DEEPSEEK_API_KEY",
            "https://api.deepseek.com/v1/chat/completions",
            {"thinking": {"type": "enabled"}, "reasoning_effort": "low"},
            "max_tokens",
            0.006,
            0.0002088,
        ),
        (
            "qwen",
            "qwen3.8-max",
            "DASHSCOPE_API_KEY",
            "https://dashscope-intl.aliyuncs.com/compatible-mode/v1/chat/completions",
            {"enable_thinking": True, "reasoning_effort": "low"},
            "max_completion_tokens",
            None,
            None,
        ),
    ],
)
@pytest.mark.parametrize("reported_usage", [True, False])
def test_native_chinese_models_stream_answer_and_usage_without_openrouter(
    monkeypatch,
    provider,
    model,
    key,
    endpoint,
    options,
    parameter,
    cached_price,
    cost,
    reported_usage,
):
    from llm_preflight.metrics import summarize
    from llm_preflight.pricing import apply_public_pricing

    captured = []
    events = [
        {
            "choices": [
                {"delta": {"reasoning_content": "private reasoning, not the answer"}}
            ]
        },
        {"choices": [{"delta": {"content": '{"queue":'}}]},
        {"choices": [{"delta": {"content": '"billing"}'}, "finish_reason": "stop"}]},
    ]
    if reported_usage:
        usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 120,
            "prompt_tokens_details": {"cached_tokens": 800},
            "completion_tokens_details": {"reasoning_tokens": 100},
        }
        if provider == "deepseek":
            usage.update(prompt_cache_hit_tokens=800, prompt_cache_miss_tokens=200)
        events.append({"choices": [], "usage": usage})

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            return iter(
                [f"data: {json.dumps(event)}\n".encode() for event in events]
                + [b"data: [DONE]\n"]
            )

    def transport(request, timeout):
        captured.append(request)
        return Response()

    monkeypatch.setenv(key, "test")
    monkeypatch.setattr("urllib.request.urlopen", transport)
    configured = {"provider": provider, "model": model}
    if provider == "qwen":
        # Model Studio's Qwen 3.8 cache-hit rate is account-console evidence,
        # not the separately bundled QwenCloud rate.
        configured.update(
            input_cost_per_million=2.0,
            output_cost_per_million=6.0,
            cached_input_cost_per_million=None,
            pricing_metadata={"source": "user override"},
        )
    client = create_client(configured, 10)
    sample = client.run(
        "Charged twice",
        {
            "system_prompt": "Return only the routing JSON",
            "max_output_tokens": 4096,
            "retry": {"max_attempts": 1},
            "provider_options": {provider: options},
        },
    )

    assert len(captured) == 1
    request = captured[0]
    assert request.full_url == endpoint
    assert "openrouter" not in request.full_url
    assert request.get_header("Authorization") == "Bearer test"
    body = json.loads(request.data)
    assert body["model"] == model and body[parameter] == 4096
    assert body["stream"] is True
    assert body["messages"] == [
        {"role": "system", "content": "Return only the routing JSON"},
        {"role": "user", "content": "Charged twice"},
    ]
    for name, value in options.items():
        assert body[name] == value
    assert "temperature" not in body
    assert ("stream_options" in body) is (provider != "zai")
    if provider != "zai":
        assert body["stream_options"] == {"include_usage": True}
    assert sample["ok"] is True and sample["retry_count"] == 0
    assert sample["response"] == '{"queue":"billing"}'
    assert sample["input_tokens"] == (1000 if reported_usage else None)
    assert sample["cached_input_tokens"] == (800 if reported_usage else None)
    assert sample["output_tokens"] == (120 if reported_usage else None)
    pricing = apply_public_pricing(client.model)
    assert pricing["cached_input_cost_per_million"] == cached_price
    actual = summarize([sample], pricing)["estimated_cost_usd"]
    if reported_usage and cost is not None:
        assert actual == pytest.approx(cost)
    else:
        assert actual is None


@pytest.mark.parametrize(
    "provider,model,key",
    [
        ("zai", "glm-5.3", "ZAI_API_KEY"),
        ("deepseek", "deepseek-flash", "DEEPSEEK_API_KEY"),
        ("qwen", "qwen3.8-max", "DASHSCOPE_API_KEY"),
    ],
)
def test_native_chinese_models_retain_native_auth_failures_without_fallback(
    monkeypatch, provider, model, key
):
    captured = []

    def transport(request, timeout):
        captured.append(request.full_url)
        raise urllib.error.HTTPError(
            request.full_url,
            401,
            "Unauthorized",
            {},
            io.BytesIO(b'{"error":{"message":"invalid native credential"}}'),
        )

    monkeypatch.setenv(key, "test")
    monkeypatch.setattr("urllib.request.urlopen", transport)
    client = create_client({"provider": provider, "model": model}, 10)
    sample = client.run("ok", {"retry": {"max_attempts": 1}})

    assert captured == [client.endpoint()]
    assert "openrouter" not in captured[0]
    assert sample["ok"] is False and sample["failure_category"] == "credentials"
    assert sample["retry_count"] == 0
    assert sample["input_tokens"] is None and sample["output_tokens"] is None
    assert "HTTP 401" in sample["error"]


@pytest.mark.parametrize(
    "provider,model",
    [
        ("qwen", "qwen3-vl-plus"),
        ("qwen", "qwen3.8-max-unreviewed"),
        ("openrouter", "qwen/qwen3.8-max-0902"),
        ("openai_compatible", "qwen3.8-max"),
    ],
)
def test_native_qwen_cap_change_keeps_other_protocols_unchanged(provider, model):
    configured = {"provider": provider, "model": model}
    if provider == "openai_compatible":
        configured["base_url"] = "https://custom.example/v1"
    body = create_client(configured, 10).body("ok", {"max_output_tokens": 42})
    assert body["max_tokens"] == 42 and "max_completion_tokens" not in body


@pytest.mark.parametrize("parameter", ["max_tokens", "max_completion_tokens"])
def test_native_qwen_preserves_an_explicit_model_token_parameter(parameter):
    client = create_client(
        {"provider": "qwen", "model": "qwen3.8-max", "max_tokens_parameter": parameter},
        10,
    )
    body = client.body(
        "ok",
        {
            "max_output_tokens": 42,
            "provider_options": {"qwen": {"enable_thinking": False}},
        },
    )
    assert client.model["max_tokens_parameter"] == parameter
    assert body[parameter] == 42
    other = (
        "max_tokens"
        if parameter == "max_completion_tokens"
        else "max_completion_tokens"
    )
    assert other not in body


@pytest.mark.parametrize(
    "provider,model,key",
    [
        ("qwen", "qwen3.8-max", "DASHSCOPE_API_KEY"),
        ("deepseek", "deepseek-flash", "DEEPSEEK_API_KEY"),
        ("zai", "glm-5.3", "ZAI_API_KEY"),
    ],
)
@pytest.mark.parametrize("scope", ["flat", "provider", "all"])
@pytest.mark.parametrize(
    "parameter",
    [
        "max_tokens",
        "max_completion_tokens",
        "max_output_tokens",
        "model",
        "messages",
        "stream",
        "stream_options",
    ],
)
@pytest.mark.parametrize("surface", ["wire", "budget", "doctor"])
def test_native_overrides_cannot_change_the_planned_request(
    monkeypatch, provider, model, key, scope, parameter, surface
):
    from llm_preflight.doctor import doctor_report
    from llm_preflight.plan import check_budget

    raw = {parameter: 4096}
    overrides = (
        raw if scope == "flat" else {provider if scope == "provider" else scope: raw}
    )
    config = {
        "prompt": "ok",
        "models": [{"provider": provider, "model": model}],
        "repetitions": 1,
        "warmups": 0,
        "max_requests": 1,
        "max_estimated_cost_usd": 0.0001,
        "request": {
            "max_output_tokens": 1,
            "retry": {"max_attempts": 1},
            "provider_options": overrides,
        },
    }
    monkeypatch.setenv(key, "test")
    # The refusal names the setting; a token limit also names the one to use.
    named = (
        "request.max_output_tokens"
        if parameter.startswith("max_")
        else f"({parameter})"
    )
    if surface == "doctor":
        report = doctor_report(config)
        assert report["ok"] is False
        assert any(named in check["message"] for check in report["checks"])
    else:
        with pytest.raises(ValueError, match=re.escape(named)):
            if surface == "budget":
                check_budget(config)
            else:
                create_client(config["models"][0], 10).body("ok", config["request"])


@pytest.mark.parametrize("surface", ["wire", "budget", "doctor"])
def test_native_qwen_legacy_answer_limit_cannot_leave_reasoning_unbounded(
    monkeypatch, surface
):
    from llm_preflight.doctor import doctor_report
    from llm_preflight.plan import check_budget

    model = {
        "provider": "qwen",
        "model": "qwen3.8-max",
        "max_tokens_parameter": "max_tokens",
    }
    config = {
        "models": [model],
        "prompt": "ok",
        "repetitions": 1,
        "warmups": 0,
        "request": {"max_output_tokens": 1},
        "max_estimated_cost_usd": 0.0001,
    }
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test")
    if surface == "doctor":
        report = doctor_report(config)
        assert report["ok"] is False
        assert any(
            "max_completion_tokens" in check["message"] for check in report["checks"]
        )
    else:
        with pytest.raises(ValueError, match="max_completion_tokens"):
            if surface == "budget":
                check_budget(config)
            else:
                create_client(model, 10).body("ok", config["request"])


def test_typesafe_rejects_the_text_smoke_adapter():
    with pytest.raises(ValueError, match="text smoke adapter"):
        create_client({"provider": "typesafe", "model": "jev-latest"}, 10)


def test_openrouter_jev_is_refused_as_a_typed_decision_model():
    with pytest.raises(ValueError, match="text smoke adapter"):
        create_client(
            {
                "provider": "openrouter",
                "model": "typesafe/jev-latest",
                "catalog_type": "decision",
            },
            10,
        )


def test_decision_catalog_type_is_refused_regardless_of_provider():
    with pytest.raises(ValueError, match="text smoke adapter"):
        create_client(
            {
                "provider": "openai_compatible",
                "model": "custom-jev",
                "base_url": "https://example.test/v1",
                "catalog_type": "decision",
            },
            10,
        )


def test_openrouter_uses_compatible_adapter():
    client = create_client({"provider": "openrouter", "model": "vendor/model"}, 10)
    assert isinstance(client, OpenAICompatibleClient)
    assert client.model["base_url"] == "https://openrouter.ai/api/v1"
    body = client.body("hello", {"max_output_tokens": 1})
    assert body["max_tokens"] == 1
    assert "max_completion_tokens" not in body


def test_openrouter_uses_openai_multipart_content_for_local_image_inputs(tmp_path):
    image = tmp_path / "receipt.png"
    image.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + (1).to_bytes(4, "big")
        + (1).to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
    )
    client = create_client({"provider": "openrouter", "model": "qwen/qwen3-vl"}, 10)

    body = client.body(
        "Read the receipt.",
        {
            "input_images": [
                {
                    "path": "receipt.png",
                    "mime_type": "image/png",
                    "width": 1,
                    "height": 1,
                    "sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
                }
            ],
            "_image_base_dir": str(tmp_path),
        },
    )

    assert body["messages"][-1]["content"][0] == {
        "type": "text",
        "text": "Read the receipt.",
    }
    assert body["messages"][-1]["content"][1]["type"] == "image_url"
    assert body["messages"][-1]["content"][1]["image_url"]["url"].startswith(
        "data:image/png;base64,"
    )


def test_qwen_model_studio_uses_the_openai_compatible_image_protocol(tmp_path):
    image = tmp_path / "receipt.png"
    image.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + (1).to_bytes(4, "big")
        + (1).to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
    )
    client = create_client(
        {
            "provider": "openai_compatible",
            "model": "qwen3-vl-plus",
            "base_url": "https://workspace.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1",
        },
        10,
    )
    body = client.body(
        "Read the receipt.",
        {
            "input_images": [
                {
                    "path": "receipt.png",
                    "mime_type": "image/png",
                    "sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
                }
            ],
            "_image_base_dir": str(tmp_path),
        },
    )

    assert client.endpoint().endswith("/compatible-mode/v1/chat/completions")
    assert body["messages"][-1]["content"][1]["type"] == "image_url"


def test_gemini_uses_inline_data_for_local_image_inputs(tmp_path):
    image = tmp_path / "receipt.png"
    image.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + (1).to_bytes(4, "big")
        + (1).to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
    )
    client = create_client({"provider": "gemini", "model": "gemini-test"}, 10)

    body = client.body(
        "Read the receipt.",
        {
            "input_images": [
                {
                    "path": "receipt.png",
                    "mime_type": "image/png",
                    "width": 1,
                    "height": 1,
                    "sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
                }
            ],
            "_image_base_dir": str(tmp_path),
        },
    )

    assert body["contents"][0]["parts"][0] == {"text": "Read the receipt."}
    assert body["contents"][0]["parts"][1]["inlineData"]["mimeType"] == "image/png"
    assert body["contents"][0]["parts"][1]["inlineData"]["data"]


def test_image_input_fails_if_the_local_file_changes_after_validation(tmp_path):
    image = tmp_path / "receipt.png"
    original = (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + (1).to_bytes(4, "big")
        + (1).to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
    )
    image.write_bytes(original)
    client = create_client({"provider": "openrouter", "model": "qwen/qwen3-vl"}, 10)
    options = {
        "input_images": [
            {
                "path": "receipt.png",
                "mime_type": "image/png",
                "sha256": hashlib.sha256(original).hexdigest(),
            }
        ],
        "_image_base_dir": str(tmp_path),
    }
    image.write_bytes(original + b"changed")

    with pytest.raises(ValueError, match="changed after configuration was loaded"):
        client.body("Read the receipt.", options)


def test_anthropic_rejects_image_inputs_instead_of_ignoring_them(tmp_path):
    image = tmp_path / "receipt.png"
    image.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + (1).to_bytes(4, "big")
        + (1).to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
    )
    client = create_client({"provider": "anthropic", "model": "claude-test"}, 10)

    with pytest.raises(ValueError, match="does not support input_images"):
        client.body(
            "Read the receipt.",
            {
                "input_images": [{"path": "receipt.png", "mime_type": "image/png"}],
                "_image_base_dir": str(tmp_path),
            },
        )


def test_openai_responses_rejects_image_inputs_instead_of_ignoring_them():
    client = create_client(
        {"provider": "openai", "model": "gpt-test", "adapter": "openai_responses"},
        10,
    )

    with pytest.raises(ValueError, match="does not support input_images"):
        client.body("Read this.", {"input_images": [{"path": "receipt.png"}]})


def test_xai_uses_the_verified_openai_compatible_image_protocol(tmp_path):
    image = tmp_path / "receipt.png"
    image.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + (1).to_bytes(4, "big")
        + (1).to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
    )
    client = create_client({"provider": "xai", "model": "grok-test"}, 10)

    body = client.body(
        "Read this.",
        {
            "input_images": [
                {
                    "path": "receipt.png",
                    "mime_type": "image/png",
                    "sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
                }
            ],
            "_image_base_dir": str(tmp_path),
        },
    )

    assert body["messages"][-1]["content"][1]["type"] == "image_url"


def test_openrouter_applies_provider_specific_options():
    client = create_client({"provider": "openrouter", "model": "vendor/model"}, 10)
    body = client.body(
        "hello",
        {
            "provider_options": {
                "gemini": {
                    "generationConfig": {"responseMimeType": "application/json"}
                },
                "openrouter": {
                    "response_format": {"type": "json_object"},
                    "include_reasoning": False,
                    "reasoning": {"enabled": False},
                },
            }
        },
    )

    assert body["response_format"] == {"type": "json_object"}
    assert body["include_reasoning"] is False
    assert body["reasoning"] == {"enabled": False}
    assert "gemini" not in body


def test_compatible_client_ignores_other_provider_options():
    client = create_client({"provider": "openai", "model": "model-a"}, 10)
    body = client.body(
        "hello",
        {
            "provider_options": {
                "gemini": {"generationConfig": {"responseMimeType": "application/json"}}
            }
        },
    )
    assert "generationConfig" not in body
    assert "gemini" not in body


def test_xai_uses_native_compatible_api_defaults():
    client = create_client({"provider": "xai", "model": "grok-4.3"}, 10)
    assert isinstance(client, OpenAICompatibleClient)
    assert client.model["base_url"] == "https://api.x.ai/v1"
    assert client.model["api_key_env"] == "XAI_API_KEY"
    assert client.headers("secret") == {"Authorization": "Bearer secret"}
    body = client.body("hello", {"max_output_tokens": 16})
    assert body["max_tokens"] == 16


def test_anthropic_request_and_events():
    client = create_client({"provider": "anthropic", "model": "claude-test"}, 10)
    assert isinstance(client, AnthropicClient)
    body = client.body(
        "hello",
        {"system_prompt": "brief", "temperature": 0, "max_output_tokens": 42},
    )
    assert body["system"] == "brief"
    assert body["max_tokens"] == 42
    text, usage = client.parse_event(
        {"delta": {"text": "hi"}, "usage": {"output_tokens": 2}}
    )
    assert text == "hi"
    assert usage["output_tokens"] == 2


def test_current_anthropic_models_omit_unsupported_temperature():
    for model in (
        "claude-sonnet-5",
        "claude-sonnet-5-5",
        "claude-sonnet-5-6",
        "claude-haiku-5-5",
        "claude-fable-5",
        "claude-fable-5-1",
        "claude-fable-5-2",
        "claude-mythos-5-2",
        "claude-opus-4-7",
        "claude-opus-4-8",
        "claude-opus-5",
        "claude-opus-5-5",
        "claude-opus-5-6",
    ):
        client = create_client({"provider": "anthropic", "model": model}, 10)
        assert "temperature" not in client.body(
            "hello", {"temperature": 0, "max_output_tokens": 16}
        )


@pytest.mark.parametrize(
    "model",
    ["claude-opus-4-5-20251101", "claude-opus-4-6", "claude-sonnet-4-6"],
)
def test_earlier_anthropic_models_keep_temperature(model):
    client = create_client({"provider": "anthropic", "model": model}, 10)
    body = client.body("hello", {"temperature": 0, "max_output_tokens": 16})
    assert body["temperature"] == 0


@pytest.mark.parametrize(
    ("model_id", "expected_cost"),
    [("claude-haiku-5-5", 0.000028), ("claude-sonnet-5-5", 0.00048)],
)
@pytest.mark.parametrize("written", [0, 100])
def test_anthropic_stream_preserves_total_input_and_cache_usage(
    monkeypatch, model_id, expected_cost, written
):
    from llm_preflight.metrics import summarize
    from llm_preflight.pricing import apply_public_pricing

    captured = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            events = [
                {
                    "type": "message_start",
                    "message": {
                        "usage": {
                            "input_tokens": 100,
                            "cache_read_input_tokens": 800,
                            "cache_creation_input_tokens": written,
                            "output_tokens": 0,
                        }
                    },
                },
                {
                    "type": "content_block_delta",
                    "delta": {"type": "thinking_delta", "thinking": "internal"},
                },
                {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": "billing"},
                },
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 20},
                },
                {"type": "message_stop"},
            ]
            return iter(f"data: {json.dumps(event)}\n".encode() for event in events)

    def transport(request, timeout):
        captured.append(json.loads(request.data))
        return Response()

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", transport)
    model = apply_public_pricing({"provider": "anthropic", "model": model_id})
    client = create_client(model, 10)

    sample = client.run(
        "I was charged twice.",
        {
            "temperature": 0,
            "max_output_tokens": 128,
            "system_prompt": "Return only the queue label.",
            "provider_options": {"anthropic": {"output_config": {"effort": "low"}}},
            "retry": {"max_attempts": 1},
        },
    )

    assert sample["ok"] is True
    assert sample["response"] == "billing"
    assert sample["input_tokens"] == 900 + written
    assert sample["cached_input_tokens"] == 800
    assert sample["cache_write_input_tokens"] == written
    assert sample["output_tokens"] == 20
    assert "temperature" not in captured[0]
    assert captured[0]["system"] == "Return only the queue label."
    assert captured[0]["output_config"] == {"effort": "low"}
    summary = summarize([sample], model)
    assert summary["input_tokens"] == 900 + written
    assert summary["cache_write_input_tokens"] == written
    if written:
        # Anthropic write prices vary by TTL; an aggregate count cannot pick one.
        assert summary["estimated_cost_usd"] is None
        assert summary["cost_coverage"]["missing_price_requests"] == 1
    else:
        assert summary["estimated_cost_usd"] == pytest.approx(expected_cost)


@pytest.mark.parametrize(
    "cache_usage",
    [
        {"cache_read_input_tokens": -1},
        {"cache_read_input_tokens": "800"},
        {"cache_creation_input_tokens": 0.5},
        {"cache_creation_input_tokens": True},
        {"cache_creation_input_tokens": None},
    ],
)
def test_anthropic_invalid_cache_usage_cannot_produce_a_cost(cache_usage):
    from llm_preflight.pricing import apply_public_pricing, estimate_sample_cost

    model = apply_public_pricing({"provider": "anthropic", "model": "claude-haiku-5-5"})
    client = create_client(model, 10)
    _, usage = client.parse_event(
        {
            "message": {
                "usage": {"input_tokens": 100, "output_tokens": 20, **cache_usage}
            }
        }
    )

    assert estimate_sample_cost(usage, model) is None


def test_gemini_request_and_events():
    client = create_client({"provider": "gemini", "model": "gemini-test"}, 10)
    assert isinstance(client, GeminiClient)
    body = client.body("hello", {"max_output_tokens": 42})
    assert body["generationConfig"]["maxOutputTokens"] == 42
    text, usage = client.parse_event(
        {
            "candidates": [{"content": {"parts": [{"text": "hi"}]}}],
            "usageMetadata": {
                "promptTokenCount": 1,
                "candidatesTokenCount": 2,
                "thoughtsTokenCount": 8,
            },
        }
    )
    assert text == "hi"
    assert usage == {"input_tokens": 1, "output_tokens": 10}


@pytest.mark.parametrize(
    "usage_metadata", [{}, {"promptTokenCount": 100}, {"thoughtsTokenCount": 8}]
)
def test_gemini_does_not_invent_missing_output_usage(usage_metadata):
    client = create_client({"provider": "gemini", "model": "gemini-test"}, 10)
    _, usage = client.parse_event({"usageMetadata": usage_metadata})
    assert usage.get("output_tokens") is None


@pytest.mark.parametrize("value", [True, -1, "2", 1.5, float("nan"), float("inf")])
def test_gemini_does_not_coerce_invalid_output_components(value):
    client = create_client({"provider": "gemini", "model": "gemini-test"}, 10)
    _, usage = client.parse_event(
        {
            "usageMetadata": {
                "promptTokenCount": 100,
                "candidatesTokenCount": value,
                "thoughtsTokenCount": 8,
            }
        }
    )
    from llm_preflight.pricing import estimate_sample_cost

    assert (
        estimate_sample_cost(
            usage, {"input_cost_per_million": 1, "output_cost_per_million": 2}
        )
        is None
    )


def test_gemini_merges_provider_specific_generation_config():
    client = create_client({"provider": "gemini", "model": "gemini-test"}, 10)
    body = client.body(
        "hello",
        {
            "temperature": 0,
            "max_output_tokens": 42,
            "provider_options": {
                "gemini": {
                    "generationConfig": {
                        "responseMimeType": "application/json",
                        "thinkingConfig": {
                            "includeThoughts": False,
                        },
                    }
                }
            },
        },
    )

    assert body["generationConfig"] == {
        "temperature": 0,
        "maxOutputTokens": 42,
        "responseMimeType": "application/json",
        "thinkingConfig": {"includeThoughts": False},
    }


def test_gemini_parser_ignores_thought_parts():
    client = create_client({"provider": "gemini", "model": "gemini-test"}, 10)

    text, usage = client.parse_event(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": "Draft: I should make JSON.", "thought": True},
                            {"text": '{"questions":[]}'},
                        ]
                    }
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 1,
                "candidatesTokenCount": 8,
            },
        }
    )

    assert text == '{"questions":[]}'
    assert usage == {"input_tokens": 1, "output_tokens": 8}


def test_custom_compatible_provider():
    client = create_client(
        {
            "provider": "openai_compatible",
            "model": "local",
            "base_url": "http://localhost:1234/v1",
        },
        10,
    )
    assert client.endpoint() == "http://localhost:1234/v1/chat/completions"


@pytest.mark.parametrize(
    ("base_url", "message"),
    [
        ("file:///etc", "http or https"),
        ("https:///missing-host", "http or https"),
        ("https://user:secret@example.test/v1", "embedded credentials"),
    ],
)
def test_custom_provider_rejects_unsafe_base_url(base_url, message):
    with pytest.raises(ValueError, match=message):
        create_client(
            {
                "provider": "openai_compatible",
                "model": "local",
                "base_url": base_url,
            },
            10,
        )


def test_compatible_client_streams_text_and_usage(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            return iter(
                [
                    b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n',
                    b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":1}}\n',
                    b"data: [DONE]\n",
                ]
            )

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda request, timeout: FakeResponse()
    )
    sample = create_client({"provider": "openai", "model": "model-a"}, 10).run(
        "hello", {"max_output_tokens": 4}
    )
    assert sample["ok"] is True
    assert sample["response"] == "hi"
    assert sample["input_tokens"] == 3
    assert sample["output_tokens"] == 1
    assert sample["error"] is None


def test_single_chunk_response_reports_no_throughput(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            return iter(
                [
                    (
                        b'data: {"choices":[{"delta":{"content":"whole body at once"},"finish_reason":"stop"}],'
                        b'"usage":{"prompt_tokens":3,"completion_tokens":140}}\n'
                    ),
                    b"data: [DONE]\n",
                ]
            )

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda request, timeout: FakeResponse()
    )
    sample = create_client({"provider": "openai", "model": "model-a"}, 10).run(
        "hello", {"max_output_tokens": 4}
    )
    assert sample["ok"] is True
    assert sample["output_tokens"] == 140
    assert sample["output_tokens_per_second"] is None


def test_incremental_stream_reports_throughput(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            return iter(
                [
                    b'data: {"choices":[{"delta":{"content":"first"}}]}\n',
                    (
                        b'data: {"choices":[{"delta":{"content":" second"},"finish_reason":"stop"}],'
                        b'"usage":{"prompt_tokens":3,"completion_tokens":2}}\n'
                    ),
                    b"data: [DONE]\n",
                ]
            )

    ticks = iter(i * 0.5 for i in range(100))
    monkeypatch.setattr("llm_preflight.client.time.perf_counter", lambda: next(ticks))
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda request, timeout: FakeResponse()
    )
    sample = create_client({"provider": "openai", "model": "model-a"}, 10).run(
        "hello", {"max_output_tokens": 4}
    )
    assert sample["ok"] is True
    assert sample["output_tokens_per_second"] is not None
    assert sample["output_tokens_per_second"] > 0


def test_burst_stream_below_generation_window_reports_no_throughput(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            return iter(
                [
                    b'data: {"choices":[{"delta":{"content":"first"}}]}\n',
                    (
                        b'data: {"choices":[{"delta":{"content":" second"},"finish_reason":"stop"}],'
                        b'"usage":{"prompt_tokens":3,"completion_tokens":140}}\n'
                    ),
                    b"data: [DONE]\n",
                ]
            )

    # Everything after the first token arrives within 1 ms — a terminal
    # burst, not incremental generation.
    ticks = iter([0.0, 3.0, 3.001, 3.002])
    monkeypatch.setattr("llm_preflight.client.time.perf_counter", lambda: next(ticks))
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda request, timeout: FakeResponse()
    )
    sample = create_client({"provider": "openai", "model": "model-a"}, 10).run(
        "hello", {"max_output_tokens": 4}
    )
    assert sample["ok"] is True
    assert sample["output_tokens_per_second"] is None


def test_client_reports_missing_key_and_http_error(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    client = create_client({"provider": "openai", "model": "model-a"}, 10)
    assert "OPENAI_API_KEY" in client.run("hello", {})["error"]

    monkeypatch.setenv("OPENAI_API_KEY", "test")

    def raise_http_error(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            429,
            "rate limited",
            {},
            io.BytesIO(b'{"error":"rate limited"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", raise_http_error)
    sample = client.run("hello", {})
    assert sample["ok"] is False
    assert sample["error"] == 'HTTP 429: {"error":"rate limited"}'


def test_client_retries_retryable_http_error_and_records_attempts(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            return iter(
                [
                    b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n',
                    b'data: {"choices":[],"usage":{"prompt_tokens":2,"completion_tokens":1}}\n',
                    b"data: [DONE]\n",
                ]
            )

    calls = 0

    def flaky_urlopen(request, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError(
                request.full_url,
                429,
                "rate limited",
                {},
                io.BytesIO(b'{"error":"rate limited"}'),
            )
        return FakeResponse()

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", flaky_urlopen)
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    sample = create_client({"provider": "openai", "model": "model-a"}, 10).run(
        "hello",
        {
            "retry": {
                "max_attempts": 2,
                "initial_delay_seconds": 0,
                "jitter": False,
            }
        },
    )

    assert sample["ok"] is True
    assert sample["response"] == "ok"
    assert sample["attempts"] == 2
    assert sample["retry_count"] == 1
    assert sample["retry_reasons"] == ["rate_limit"]


def test_client_retries_rate_limit_once_by_default(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            return iter(
                [
                    b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n',
                    b"data: [DONE]\n",
                ]
            )

    calls = 0

    def flaky_urlopen(request, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError(
                request.full_url,
                429,
                "rate limited",
                {},
                io.BytesIO(b'{"error":"rate limited"}'),
            )
        return FakeResponse()

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", flaky_urlopen)
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    sample = create_client({"provider": "openai", "model": "model-a"}, 10).run(
        "hello", {}
    )

    assert calls == 2
    assert sample["ok"] is True
    assert sample["retry_reasons"] == ["rate_limit"]


def test_client_does_not_retry_non_retryable_http_error(monkeypatch):
    calls = 0

    def bad_request(request, timeout):
        nonlocal calls
        calls += 1
        raise urllib.error.HTTPError(
            request.full_url,
            400,
            "bad request",
            {},
            io.BytesIO(b'{"error":"unsupported parameter"}'),
        )

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", bad_request)

    sample = create_client({"provider": "openai", "model": "model-a"}, 10).run(
        "hello", {"retry": {"max_attempts": 3, "initial_delay_seconds": 0}}
    )

    assert calls == 1
    assert sample["ok"] is False
    assert sample["attempts"] == 1
    assert sample["retry_count"] == 0
    assert sample["failure_category"] == "unsupported_parameter"


def test_client_rejects_an_oversized_streaming_response(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            return iter([b"data: " + b"x" * MAX_RESPONSE_BYTES])

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda request, timeout: FakeResponse()
    )

    sample = create_client({"provider": "openai", "model": "model-a"}, 10).run(
        "hello", {"retry": {"max_attempts": 1}}
    )

    assert sample["ok"] is False
    assert "8 MiB safety limit" in sample["error"]


def test_client_bounds_a_streaming_line_without_a_newline(monkeypatch):
    class Body(io.BytesIO):
        largest = 0

        def readline(self, size=-1):
            line = super().readline(size)
            Body.largest = max(Body.largest, len(line))
            return line

        def __next__(self):
            line = self.readline()
            if not line:
                raise StopIteration
            return line

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda request, timeout: Body(b"x" * (MAX_RESPONSE_BYTES * 2)),
    )

    sample = create_client({"provider": "openai", "model": "model-a"}, 10).run(
        "hello", {"retry": {"max_attempts": 1}}
    )

    assert sample["ok"] is False
    assert "8 MiB safety limit" in sample["error"]
    assert Body.largest <= MAX_RESPONSE_BYTES + 1


def test_retry_delay_adds_bounded_jitter(monkeypatch):
    monkeypatch.setattr("llm_preflight.client.random.uniform", lambda low, high: 0.125)

    delay = _retry_delay(
        {
            "initial_delay_seconds": 0.5,
            "max_delay_seconds": 1,
            "backoff_multiplier": 2,
            "jitter_seconds": 0.2,
        },
        1,
    )

    assert delay == 0.625


_DEFAULT_RETRY = {
    "initial_delay_seconds": 0.25,
    "max_delay_seconds": 4,
    "backoff_multiplier": 2,
    "jitter_seconds": 0,
}


def test_ordinary_retry_delays_are_unchanged():
    delays = [_retry_delay(_DEFAULT_RETRY, index) for index in range(1, 7)]

    assert delays == [0.25, 0.5, 1, 2, 4, 4]


@pytest.mark.parametrize(
    "extra",
    [{"backoff_multiplier": 1e308}, {"jitter_seconds": float("inf")}],
    ids=["multiplier", "jitter"],
)
def test_retry_delay_is_never_longer_than_python_accepts(monkeypatch, extra):
    monkeypatch.setattr("llm_preflight.client.random.uniform", lambda low, high: high)
    config = {**_DEFAULT_RETRY, "max_delay_seconds": float("inf"), **extra}

    assert _retry_delay(config, 3) == 9_000_000_000


_NAN_CAP_RETRY = {
    "initial_delay_seconds": 1e10,
    "jitter_seconds": 1e10,
    "max_delay_seconds": float("nan"),
    "max_attempts": 3,
}


def test_a_nan_retry_cap_waits_zero_seconds():
    assert _retry_delay(retry_config({"retry": _NAN_CAP_RETRY}), 1) == 0


@pytest.mark.parametrize("concurrency", [1, 2])
@pytest.mark.parametrize(
    "retry",
    [
        {"backoff_multiplier": 1e308, "max_delay_seconds": 0, "max_attempts": 4},
        {"max_delay_seconds": 0, "max_attempts": 1100},
        {
            "backoff_multiplier": float("inf"),
            "initial_delay_seconds": 0,
            "jitter_seconds": 0,
            "max_attempts": 3,
        },
        _NAN_CAP_RETRY,
    ],
    ids=["huge_multiplier", "many_attempts", "infinite_multiplier", "nan_cap"],
)
def test_huge_retry_settings_do_not_end_a_run_in_a_traceback(
    tmp_path, monkeypatch, retry, concurrency
):
    def timed_out(*_args, **_kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", timed_out)
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [{"provider": "openai", "model": "model-a"}],
                "repetitions": 2,
                "concurrency": concurrency,
                "request": {"retry": retry},
            }
        )
    )

    result = run_benchmark(load_prepared_config(path))

    samples = result["models"][0]["samples"]
    assert [(s["attempts"], s["failure_category"]) for s in samples] == [
        (retry["max_attempts"], "timeout")
    ] * 2


def test_openai_compatible_provider_options_are_not_sent_as_a_bogus_field():
    client = create_client(
        {
            "provider": "openai_compatible",
            "model": "local",
            "base_url": "https://example.test/v1",
        },
        10,
    )

    body = client.body(
        "hello", {"provider_options": {"openai_compatible": {"seed": 7}}}
    )

    assert body["seed"] == 7
    assert "openai_compatible" not in body


def test_gemini_honors_explicit_temperature_capability_override():
    client = create_client(
        {"provider": "gemini", "model": "gemini-test", "supports_temperature": False},
        10,
    )

    assert (
        "temperature"
        not in client.body("hello", {"temperature": 0.2})["generationConfig"]
    )


def test_statusless_malformed_stream_is_not_retried(monkeypatch):
    calls = 0

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            return iter([b"data: not-json\n"])

    def bad_stream(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return FakeResponse()

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", bad_stream)
    sample = create_client({"provider": "openai", "model": "model-a"}, 10).run(
        "hello", {"retry": {"max_attempts": 3, "initial_delay_seconds": 0}}
    )

    assert calls == 1
    assert sample["failure_category"] == "provider_error"


def test_openai_responses_honors_retry_configuration(monkeypatch):
    calls = 0

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, *_args):
            return b'{"output_text":"ok","usage":{}}'

    def flaky(request, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError(
                request.full_url, 429, "rate", {}, io.BytesIO(b"rate limited")
            )
        return FakeResponse()

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", flaky)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    sample = create_client(
        {"provider": "openai", "model": "model-a", "adapter": "openai_responses"}, 10
    ).run("hello", {"retry": {"max_attempts": 2, "initial_delay_seconds": 0}})

    assert calls == 2
    assert sample["retry_reasons"] == ["rate_limit"]


def test_success_latency_excludes_previous_retry_and_backoff(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            return iter(
                [
                    b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n',
                    b"data: [DONE]\n",
                ]
            )

    calls = 0

    def flaky(request, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError(
                request.full_url, 429, "rate", {}, io.BytesIO()
            )
        return FakeResponse()

    timestamps = iter([0.0, 1.0, 10.0, 12.0, 15.0])
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", flaky)
    monkeypatch.setattr(
        "llm_preflight.client.time.perf_counter", lambda: next(timestamps)
    )
    monkeypatch.setattr("time.sleep", lambda _seconds: None)

    sample = create_client({"provider": "openai", "model": "model-a"}, 10).run(
        "hello", {"retry": {"max_attempts": 2, "initial_delay_seconds": 1}}
    )

    assert sample["latency_seconds"] == 5.0
    assert sample["ttft_seconds"] == 2.0


def test_transient_socket_errors_are_retried_by_exception_type(monkeypatch):
    calls = 0

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            return iter([b'data: {"choices":[{"delta":{"content":"ok"}}]}\n'])

    def flaky(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionRefusedError("Connection refused")
        return FakeResponse()

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", flaky)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    sample = create_client({"provider": "openai", "model": "model-a"}, 10).run(
        "hello", {"retry": {"max_attempts": 2, "initial_delay_seconds": 0}}
    )

    assert calls == 2
    assert sample["retry_reasons"] == ["network"]


@pytest.mark.parametrize("model", ["gemini-3.5-flash", "gemini-3.6-flash"])
@pytest.mark.parametrize(
    "sampling",
    [
        {"temperature": 0, "topP": 0.8, "topK": 8},
        {"temperature": 2.5, "topP": 1.5, "topK": -1},
    ],
)
def test_gemini_3_flash_sends_sampling_values_unchanged(model, sampling):
    client = create_client({"provider": "gemini", "model": model}, 10)
    body = client.body(
        "hello",
        {
            "temperature": 0,
            "max_output_tokens": 42,
            "provider_options": {"gemini": {"generationConfig": sampling}},
        },
    )
    assert {key: body["generationConfig"][key] for key in sampling} == sampling


@pytest.mark.parametrize("model", ["gemini-3.5-flash", "gemini-3.6-flash"])
def test_gemini_request_ends_with_a_user_turn(model):
    client = create_client({"provider": "gemini", "model": model}, 10)
    body = client.body("hello", {"max_output_tokens": 42})
    assert body["contents"][-1] == {"role": "user", "parts": [{"text": "hello"}]}


GEMINI_4_MODELS = [
    "gemini-4-argon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-helium",
]


@pytest.mark.parametrize("model", ["gemini-3.8-flash", *GEMINI_4_MODELS])
def test_gemini_provider_options_cannot_bypass_the_planned_output_budget(model):
    client = create_client({"provider": "gemini", "model": model}, 10)
    with pytest.raises(ValueError, match=r"request.max_output_tokens"):
        client.body(
            "hello",
            {
                "max_output_tokens": 42,
                "provider_options": {
                    "gemini": {"generationConfig": {"maxOutputTokens": 32768}}
                },
            },
        )
    assert (
        client.body(
            "hello",
            {
                "max_output_tokens": 42,
                "provider_options": {
                    "gemini": {"generationConfig": {"maxOutputTokens": 42}}
                },
            },
        )["generationConfig"]["maxOutputTokens"]
        == 42
    )


@pytest.mark.parametrize("model", GEMINI_4_MODELS)
@pytest.mark.parametrize("limit", [256, 32768, 65536])
def test_gemini_4_preserves_explicit_limits_and_omits_ignored_sampling(model, limit):
    client = create_client(
        {
            "provider": "gemini",
            "model": model,
            "capabilities": {"temperature": True},
        },
        10,
    )
    body = client.body(
        "hello",
        {
            "temperature": 0,
            "max_output_tokens": limit,
            "provider_options": {
                "gemini": {
                    "generationConfig": {
                        "temperature": 0.5,
                        "topP": 0.8,
                        "topK": 8,
                        "thinkingConfig": {"thinkingLevel": "LOW"},
                    }
                }
            },
        },
    )
    assert body["generationConfig"] == {
        "maxOutputTokens": limit,
        "thinkingConfig": {"thinkingLevel": "LOW"},
    }
    assert client.body("hello", {})["generationConfig"] == {"maxOutputTokens": 256}


_MINIMAL_OPTIONS = {
    "generationConfig": {"thinkingConfig": {"thinkingLevel": "MINIMAL"}}
}
_UNSUPPORTED_GEMINI_4_CASES = [
    (model, options, limit, message)
    for model in GEMINI_4_MODELS
    for options, limit, message in [
        ({"cachedContent": "cachedContents/example"}, 32768, "implicit caching"),
        ({}, 65537, "65536"),
        (
            {"generationConfig": {"thinkingConfig": {"thinkingLevel": "EXTREME"}}},
            32768,
            "thinkingLevel must be",
        ),
    ]
] + [
    (model, _MINIMAL_OPTIONS, 32768, "thinkingLevel must be LOW, MEDIUM, HIGH")
    for model in GEMINI_4_MODELS
    if model != "gemini-helium"
]


@pytest.mark.parametrize(
    "model,provider_options,limit,message", _UNSUPPORTED_GEMINI_4_CASES
)
def test_gemini_4_unsupported_options_fail_before_transport(
    monkeypatch, model, provider_options, limit, message
):
    def unexpected_transport(*args, **kwargs):
        pytest.fail("unsupported request must fail before network transport")

    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", unexpected_transport)
    sample = create_client({"provider": "gemini", "model": model}, 10).run(
        "hello",
        {
            "max_output_tokens": limit,
            "provider_options": {"gemini": provider_options},
            "retry": {"max_attempts": 1},
        },
    )
    assert sample["ok"] is False
    assert message in sample["error"]


@pytest.mark.parametrize("model_id", GEMINI_4_MODELS)
@pytest.mark.parametrize("level", ["LOW", "MEDIUM", "HIGH"])
def test_gemini_4_generate_content_protocol_and_cost(
    monkeypatch, snapshot_review_day, model_id, level
):
    from llm_preflight.pricing import apply_public_pricing, estimate_sample_cost

    captured = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            event = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "private thought", "thought": True},
                                {"text": "ready"},
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 1000,
                    "cachedContentTokenCount": 800,
                    "candidatesTokenCount": 20,
                    "thoughtsTokenCount": 80,
                },
            }
            return iter([f"data: {json.dumps(event)}\n".encode()])

    def transport(request, timeout):
        captured.append((request.full_url, json.loads(request.data)))
        return Response()

    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", transport)
    model = apply_public_pricing({"provider": "gemini", "model": model_id})
    sample = create_client(model, 10).run(
        "Reply with ready.",
        {
            "system_prompt": "Return only the requested label.",
            "temperature": 0,
            "max_output_tokens": 32768,
            "retry": {"max_attempts": 1},
            "provider_options": {
                "gemini": {
                    "generationConfig": {"thinkingConfig": {"thinkingLevel": level}}
                }
            },
        },
    )
    assert sample["ok"] is True
    assert sample["response"] == "ready"
    assert sample["input_tokens"] == 1000
    assert sample["cached_input_tokens"] == 800
    assert sample["output_tokens"] == 100
    # gemini-4-argon and gemini-4-carbon move to 4/20 on 2026-12-01.
    expected_cost = {
        "gemini-4-hydrogen": 0.00111,
        "gemini-4-neon": 0.00222,
        "gemini-helium": 0.00111,
    }.get(model_id, 0.00296)
    assert estimate_sample_cost(sample, model) == pytest.approx(expected_cost)
    assert captured == [
        (
            f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:streamGenerateContent?alt=sse",
            {
                "contents": [
                    {"role": "user", "parts": [{"text": "Reply with ready."}]}
                ],
                "systemInstruction": {
                    "parts": [{"text": "Return only the requested label."}]
                },
                "generationConfig": {
                    "maxOutputTokens": 32768,
                    "thinkingConfig": {"thinkingLevel": level},
                },
            },
        )
    ]


@pytest.mark.parametrize("thinking", [None, [], "LOW"])
def test_gemini_4_malformed_thinking_config_is_a_normal_pretransport_failure(
    monkeypatch, thinking
):
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    sample = create_client({"provider": "gemini", "model": "gemini-4-argon"}, 10).run(
        "hello",
        {
            "max_output_tokens": 32768,
            "retry": {"max_attempts": 1},
            "provider_options": {
                "gemini": {"generationConfig": {"thinkingConfig": thinking}}
            },
        },
    )
    assert sample["ok"] is False
    assert "thinkingConfig must be an object" in sample["error"]


def test_gemini_4_http_error_remains_a_provider_failure(monkeypatch):
    def transport(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            400,
            "invalid request",
            {},
            io.BytesIO(b'{"error":{"message":"unsupported option"}}'),
        )

    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", transport)
    sample = create_client({"provider": "gemini", "model": "gemini-4-argon"}, 10).run(
        "hello", {"max_output_tokens": 32768, "retry": {"max_attempts": 1}}
    )
    assert sample["ok"] is False
    assert sample["failure_category"] == "provider_error"
    assert sample["output_tokens"] is None
    assert "HTTP 400" in sample["error"]


@pytest.mark.parametrize("model", GEMINI_4_MODELS)
def test_gemini_4_thinking_only_truncation_cannot_pass_the_contract(monkeypatch, model):
    from llm_preflight.profiles import evaluate_response

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            event = {
                "candidates": [
                    {
                        "finishReason": "MAX_TOKENS",
                        "content": {"parts": [{"text": "ready", "thought": True}]},
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 10,
                    "candidatesTokenCount": 0,
                    "thoughtsTokenCount": 256,
                },
            }
            return iter([f"data: {json.dumps(event)}\n".encode()])

    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: Response())
    sample = create_client({"provider": "gemini", "model": model}, 10).run(
        "Reply with ready", {}
    )
    assert sample["response"] == ""
    assert sample["output_tokens"] == 256
    assert (
        evaluate_response(sample["response"], {"type": "exact", "expected": "ready"})[
            "valid"
        ]
        is False
    )


class _StreamResponse:
    """A provider's server-sent events, as `urllib.request.urlopen` yields them."""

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
            [f"data: {json.dumps(event)}\n".encode() for event in self.events]
            + [b"data: [DONE]\n"]
        )


def _chat_chunk(model, text=None, usage=None, finish=None):
    chunk = {
        "id": "chatcmpl-fixture",
        "object": "chat.completion.chunk",
        "created": 1_791_000_000,
        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": finish}]
        if text
        else [],
    }
    if model is not None:
        chunk["model"] = model
    if usage is not None:
        chunk["usage"] = usage
    return chunk


def _chat_stream(model):
    return [
        _chat_chunk(model, "bill"),
        _chat_chunk(model, "ing", finish="stop"),
        _chat_chunk(model, usage={"prompt_tokens": 9, "completion_tokens": 2}),
    ]


@pytest.mark.parametrize(
    ("configured", "key", "events", "observed"),
    [
        (
            {"provider": "openai", "model": "gpt-4.1-mini"},
            "OPENAI_API_KEY",
            _chat_stream("gpt-4.1-mini-2025-04-14"),
            "gpt-4.1-mini-2025-04-14",
        ),
        (
            {"provider": "openrouter", "model": "z-ai/glm-5.3"},
            "OPENROUTER_API_KEY",
            _chat_stream("z-ai/glm-5.3-20260901"),
            "z-ai/glm-5.3-20260901",
        ),
        (
            {"provider": "deepseek", "model": "deepseek-flash"},
            "DEEPSEEK_API_KEY",
            _chat_stream("deepseek-v4.1-flash"),
            "deepseek-v4.1-flash",
        ),
        (
            {"provider": "qwen", "model": "qwen3.8-max"},
            "DASHSCOPE_API_KEY",
            _chat_stream("qwen3.8-max-0902"),
            "qwen3.8-max-0902",
        ),
        (
            {"provider": "zai", "model": "glm-5.3"},
            "ZAI_API_KEY",
            _chat_stream("glm-5.3"),
            "glm-5.3",
        ),
        (
            {"provider": "anthropic", "model": "claude-sonnet-5-5"},
            "ANTHROPIC_API_KEY",
            [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_fixture",
                        "type": "message",
                        "role": "assistant",
                        "model": "claude-sonnet-5-5-20260901",
                        "content": [],
                        "usage": {"input_tokens": 9, "output_tokens": 1},
                    },
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "billing"},
                },
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 2},
                },
                {"type": "message_stop"},
            ],
            "claude-sonnet-5-5-20260901",
        ),
        (
            {"provider": "gemini", "model": "gemini-4-argon"},
            "GEMINI_API_KEY",
            [
                {
                    "candidates": [{"content": {"parts": [{"text": "bill"}]}}],
                    "modelVersion": "gemini-4-argon-001",
                    "responseId": "fixture",
                },
                {
                    "candidates": [
                        {
                            "content": {"parts": [{"text": "ing"}]},
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 9,
                        "candidatesTokenCount": 2,
                    },
                    "modelVersion": "gemini-4-argon-001",
                    "responseId": "fixture",
                },
            ],
            "gemini-4-argon-001",
        ),
    ],
    ids=["openai", "openrouter", "deepseek", "qwen", "zai", "anthropic", "gemini"],
)
def test_stream_records_the_model_the_provider_reported(
    monkeypatch, configured, key, events, observed
):
    monkeypatch.setenv(key, "test")
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda request, timeout: _StreamResponse(events)
    )

    sample = create_client(configured, 10).run(
        "Charged twice", {"max_output_tokens": 64, "retry": {"max_attempts": 1}}
    )

    assert sample["ok"] is True
    assert sample["response"] == "billing"
    assert sample["observed_model"] == observed


def test_responses_api_records_the_model_the_provider_reported(monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, *args):
            return json.dumps(
                {
                    "id": "resp_fixture",
                    "object": "response",
                    "status": "completed",
                    "model": "gpt-6.1-sol-2026-09-30",
                    "output_text": "billing",
                    "usage": {"input_tokens": 9, "output_tokens": 2},
                }
            ).encode()

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout: Response())

    sample = create_client(
        {"provider": "openai", "model": "gpt-6.1-sol", "adapter": "openai_responses"},
        10,
    ).run("Charged twice", {"retry": {"max_attempts": 1}})

    assert sample["observed_model"] == "gpt-6.1-sol-2026-09-30"


@pytest.mark.parametrize(
    ("models", "observed"),
    [
        (
            ["gpt-4.1-mini-b", "gpt-4.1-mini-a", "gpt-4.1-mini-b"],
            ["gpt-4.1-mini-a", "gpt-4.1-mini-b"],
        ),
        ([None, None, None], None),
        (["", 7, "gpt\x1b[31m"], None),
        ([None, "x" * 257, "gpt-4.1-mini-a"], "gpt-4.1-mini-a"),
    ],
    ids=["disagreeing", "absent", "malformed", "oversized"],
)
def test_stream_records_every_distinct_reported_model_and_never_guesses(
    monkeypatch, models, observed
):
    events = [
        _chat_chunk(models[0], "bill"),
        _chat_chunk(models[1], "ing", finish="stop"),
        _chat_chunk(models[2], usage={"prompt_tokens": 9, "completion_tokens": 2}),
    ]
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda request, timeout: _StreamResponse(events)
    )

    sample = create_client({"provider": "openai", "model": "gpt-4.1-mini"}, 10).run(
        "Charged twice", {"retry": {"max_attempts": 1}}
    )

    assert sample["observed_model"] == observed


def test_a_failed_request_reports_no_observed_model(monkeypatch):
    def refuse(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 400, "bad", {}, io.BytesIO(b"bad request")
        )

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", refuse)

    sample = create_client({"provider": "openai", "model": "gpt-4.1-mini"}, 10).run(
        "Charged twice", {"retry": {"max_attempts": 1}}
    )

    assert sample["ok"] is False
    assert sample["observed_model"] is None


TOOL_CALL_ERROR = (
    "provider returned a tool call; preflight checks text responses "
    "and does not execute tools"
)
_TOOL_DELTA = {
    "tool_calls": [
        {
            "index": 0,
            "id": "call_secret_id",
            "function": {"name": "lookup_secret_tool", "arguments": '{"q":"s3cret"}'},
        }
    ]
}
_GENERIC = {
    "provider": "openai_compatible",
    "model": "m",
    "base_url": "https://example.com/v1",
    "api_key_env": "CUSTOM_KEY",
}
_ANTHROPIC = {"provider": "anthropic", "model": "claude-sonnet-4-5"}
_GEMINI = {"provider": "gemini", "model": "gemini-2.5-flash"}


def _chat_delta(delta, finish=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _anthropic_events(*blocks, stop="end_turn"):
    events = [{"type": "message_start", "message": {"model": "m", "usage": {}}}]
    for block in blocks:
        events.append(
            {"type": "content_block_start", "index": 0, "content_block": block}
        )
        if block["type"] == "text":
            events.append(
                {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": block["text"]},
                }
            )
    events.append({"type": "message_delta", "delta": {"stop_reason": stop}})
    events.append({"type": "message_stop"})
    return events


def _gemini_event(parts=(), finish=None):
    candidate = {"content": {"parts": list(parts)}}
    if finish:
        candidate["finishReason"] = finish
    return {"candidates": [candidate]}


_CALL_PART = {"functionCall": {"name": "lookup_secret_tool", "args": {"q": "s3cret"}}}
_TOOL_USE = {"type": "tool_use", "id": "t", "name": "lookup_secret_tool"}
_TOOL_CASES = {
    "generic-only": (_GENERIC, [_chat_delta(_TOOL_DELTA, "tool_calls")]),
    "generic-text-then-call": (
        _GENERIC,
        [_chat_delta({"content": "Looking"}), _chat_delta(_TOOL_DELTA)],
    ),
    "generic-legacy-function-call": (
        _GENERIC,
        [_chat_delta({"function_call": {"name": "lookup_secret_tool"}})],
    ),
    "generic-finish-reason": (
        _GENERIC,
        [_chat_delta({"content": "x"}, "function_call")],
    ),
    "generic-finish-tool-calls": (
        _GENERIC,
        [_chat_delta({"content": "x"}, "tool_calls")],
    ),
    "anthropic-tool-block-without-message-delta": (
        _ANTHROPIC,
        _anthropic_events(_TOOL_USE)[:2],
    ),
    "anthropic-only": (_ANTHROPIC, _anthropic_events(_TOOL_USE, stop="tool_use")),
    "anthropic-text-then-call": (
        _ANTHROPIC,
        _anthropic_events(
            {"type": "text", "text": "Looking"}, _TOOL_USE, stop="tool_use"
        ),
    ),
    "gemini-only": (_GEMINI, [_gemini_event([_CALL_PART])]),
    "gemini-text-and-call": (
        _GEMINI,
        [_gemini_event([{"text": "Looking"}, _CALL_PART])],
    ),
}


def _run_stream(monkeypatch, model, events, options=None, calls=None):
    for name in (
        "CUSTOM_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "MISTRAL_API_KEY",
    ):
        monkeypatch.setenv(name, "test")

    def fake(request, timeout):
        if calls is not None:
            calls.append(request)
        return _StreamResponse(events)

    monkeypatch.setattr("urllib.request.urlopen", fake)
    return create_client(model, 10).run(
        "hello", {"max_output_tokens": 8, **(options or {})}
    )


@pytest.mark.parametrize("case", sorted(_TOOL_CASES))
def test_tool_call_response_is_a_failed_request(monkeypatch, case):
    model, events = _TOOL_CASES[case]
    sample = _run_stream(monkeypatch, model, events)
    assert sample["ok"] is False
    assert sample["response"] == ""
    assert sample["failure_category"] == "provider_error"
    assert sample["error"] == TOOL_CALL_ERROR
    assert "lookup_secret_tool" not in sample["error"]
    assert "s3cret" not in sample["error"]


@pytest.mark.parametrize(
    "reason", ["MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL", "TOO_MANY_TOOL_CALLS"]
)
def test_gemini_tool_finish_reason_is_a_failed_request(monkeypatch, reason):
    sample = _run_stream(monkeypatch, _GEMINI, [_gemini_event([], reason)])
    assert sample["ok"] is False
    assert sample["error"] == TOOL_CALL_ERROR


@pytest.mark.parametrize(
    "model_id", ["claude-fable-5-1", "claude-fable-5-2", "claude-mythos-5-2"]
)
def test_strict_anthropic_tool_use_reports_the_tool_call_error(monkeypatch, model_id):
    model = {"provider": "anthropic", "model": model_id}
    events = _anthropic_events(_TOOL_USE, stop="tool_use")
    assert _run_stream(monkeypatch, model, events)["error"] == TOOL_CALL_ERROR


def test_fable_5_2_rejects_incomplete_stop_reason(monkeypatch):
    model = {"provider": "anthropic", "model": "claude-fable-5-2"}
    events = _anthropic_events({"type": "text", "text": "cut"}, stop="max_tokens")
    sample = _run_stream(monkeypatch, model, events)
    assert sample["ok"] is False
    assert sample["error"] == (
        "provider stopped before a complete text response (stop_reason max_tokens)"
    )


INCOMPLETE_STREAM_ERROR = "provider stream ended before a complete response"
_TEXT = {"type": "text", "text": "bill"}
_COMPLETE_ANTHROPIC = _anthropic_events(_TEXT)
_CUT_OFF_STREAMS = {
    "anthropic-no-message-stop": (_ANTHROPIC, _COMPLETE_ANTHROPIC[:-1]),
    "anthropic-no-message-delta": (
        _ANTHROPIC,
        [e for e in _COMPLETE_ANTHROPIC if e["type"] != "message_delta"],
    ),
    "anthropic-after-text": (_ANTHROPIC, _COMPLETE_ANTHROPIC[:-2]),
    "gemini-no-finish-reason": (_GEMINI, [_gemini_event([{"text": "bill"}])]),
}


@pytest.mark.parametrize("case", sorted(_CUT_OFF_STREAMS))
def test_cut_off_stream_is_a_failed_request(monkeypatch, case):
    model, events = _CUT_OFF_STREAMS[case]
    sample = _run_stream(monkeypatch, model, events)
    assert sample["ok"] is False
    assert sample["error"] == INCOMPLETE_STREAM_ERROR
    assert sample["response"] == ""
    assert sample["input_tokens"] is None
    assert sample["output_tokens"] is None


@pytest.mark.parametrize("case", sorted(_CUT_OFF_STREAMS))
def test_cut_off_stream_never_passes_or_gets_a_cost(monkeypatch, case):
    from llm_preflight.runner import run_benchmark

    model, events = _CUT_OFF_STREAMS[case]
    for name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.setenv(name, "test")
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda request, timeout: _StreamResponse(events)
    )
    result = run_benchmark(
        {
            "prompt": "hello",
            "validation": {"max_chars": 500},
            "models": [model],
            "repetitions": 1,
            "warmups": 0,
        }
    )
    assert result["decision"]["state"] == "fail"
    assert "api_failure" in json.dumps(result["decision"])
    assert result["models"][0]["summary"]["estimated_cost_usd"] is None


_STOPPED = "provider stopped before a complete text response"


def _anthropic_usage_events(stop):
    events = _anthropic_events(_TEXT, stop=stop)
    events[0]["message"]["usage"] = {"input_tokens": 100, "output_tokens": 1}
    events[-2]["usage"] = {"output_tokens": 900}
    return events


def _chat_usage_events(finish):
    return [
        _chat_delta({"content": "bill"}, finish),
        {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 900}},
    ]


def _gemini_usage_events(finish):
    return [
        _gemini_event([{"text": "bill"}], finish),
        {"usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 900}},
    ]


_USAGE_ROUTES = {
    "anthropic": (_ANTHROPIC, _anthropic_usage_events("max_tokens")),
    "chat": (_GENERIC, _chat_usage_events("length")),
    "gemini": (_GEMINI, _gemini_usage_events("MAX_TOKENS")),
}


@pytest.mark.parametrize(
    "reason",
    [
        "max_tokens",
        "refusal",
        "pause_turn",
        "model_context_window_exceeded",
        "something_new",
    ],
)
@pytest.mark.parametrize("model_id", ["claude-sonnet-5-5", "claude-opus-5-5"])
def test_anthropic_incomplete_stop_reason_fails_on_every_model(
    monkeypatch, model_id, reason
):
    model = {"provider": "anthropic", "model": model_id}
    sample = _run_stream(monkeypatch, model, _anthropic_events(_TEXT, stop=reason))
    assert sample["ok"] is False
    assert sample["response"] == ""
    assert sample["response_chars"] == 0
    assert sample["failure_category"] == "provider_error"
    assert sample["error"] == f"{_STOPPED} (stop_reason {reason})"


@pytest.mark.parametrize("reason", ["end_turn", "stop_sequence"])
@pytest.mark.parametrize(
    "model_id", ["claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2"]
)
def test_anthropic_end_turn_and_stop_sequence_pass_on_every_model(
    monkeypatch, model_id, reason
):
    model = {"provider": "anthropic", "model": model_id}
    sample = _run_stream(monkeypatch, model, _anthropic_events(_TEXT, stop=reason))
    assert sample["ok"] is True
    assert sample["response"] == "bill"


def test_anthropic_message_delta_without_stop_reason_fails(monkeypatch):
    events = _anthropic_events(_TEXT, stop=None)
    sample = _run_stream(monkeypatch, _ANTHROPIC, events)
    assert sample["ok"] is False
    assert sample["error"] == f"{_STOPPED} (stop_reason missing)"


_CHAT_ROUTES = {
    "openai": {"provider": "openai", "model": "gpt-4.1-mini"},
    "openrouter": {"provider": "openrouter", "model": "z-ai/glm-5.3"},
    "xai": {"provider": "xai", "model": "grok-4"},
    "deepseek": {"provider": "deepseek", "model": "deepseek-flash"},
    "qwen": {"provider": "qwen", "model": "qwen3.8-max"},
    "openai_compatible": _GENERIC,
}


@pytest.mark.parametrize("reason", ["length", "content_filter", "error", "eos_token"])
@pytest.mark.parametrize("route", sorted(_CHAT_ROUTES))
def test_chat_completions_finish_reason_other_than_stop_fails(
    monkeypatch, route, reason
):
    for name in (
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "XAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "DASHSCOPE_API_KEY",
    ):
        monkeypatch.setenv(name, "test")
    sample = _run_stream(
        monkeypatch, _CHAT_ROUTES[route], [_chat_delta({"content": "x"}, reason)]
    )
    assert sample["ok"] is False
    assert sample["error"] == f"{_STOPPED} (finish_reason {reason})"


_FINAL_USAGE = {"prompt_tokens": 9, "completion_tokens": 2}
_CUT_CHAT_STREAMS = {
    "final-usage": [
        _chat_delta({"content": "bill"}),
        {"choices": [], "usage": _FINAL_USAGE},
    ],
    "every-chunk-usage": [
        {**_chat_delta({"content": "bill"}), "usage": _FINAL_USAGE},
        {**_chat_delta({"content": "ing"}), "usage": _FINAL_USAGE},
    ],
    "empty-finish-reason": [_chat_delta({"content": "bill"}, "")],
}


def _set_chat_keys(monkeypatch):
    for name in (
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "XAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "DASHSCOPE_API_KEY",
        "ZAI_API_KEY",
    ):
        monkeypatch.setenv(name, "test")


@pytest.mark.parametrize("shape", sorted(_CUT_CHAT_STREAMS))
@pytest.mark.parametrize("route", sorted(_CHAT_ROUTES))
def test_chat_cut_stream_without_finish_reason_fails(monkeypatch, route, shape):
    _set_chat_keys(monkeypatch)
    sample = _run_stream(monkeypatch, _CHAT_ROUTES[route], _CUT_CHAT_STREAMS[shape])
    assert sample["ok"] is False
    assert sample["error"] == INCOMPLETE_STREAM_ERROR
    assert sample["response"] == ""
    assert sample["input_tokens"] is None
    assert sample["output_tokens"] is None


@pytest.mark.parametrize("model_id", ["glm-5.3", "glm-5.4", "glm-5.3-flash"])
@pytest.mark.parametrize("shape", ["final-usage", "every-chunk-usage"])
def test_zai_cut_stream_fails_on_every_model(monkeypatch, model_id, shape):
    _set_chat_keys(monkeypatch)
    model = {"provider": "zai", "model": model_id}
    sample = _run_stream(monkeypatch, model, _CUT_CHAT_STREAMS[shape])
    assert sample["ok"] is False
    assert sample["error"] == INCOMPLETE_STREAM_ERROR
    assert sample["output_tokens"] is None


@pytest.mark.parametrize("route", ["openai_compatible", "zai"])
def test_cut_chat_stream_fails_the_run_with_unknown_cost(monkeypatch, route):
    from llm_preflight.runner import run_benchmark

    _set_chat_keys(monkeypatch)
    monkeypatch.setenv("CUSTOM_KEY", "test")
    model = (
        _GENERIC
        if route == "openai_compatible"
        else {
            "provider": "zai",
            "model": "glm-5.3",
        }
    )
    events = _CUT_CHAT_STREAMS["every-chunk-usage"]
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda request, timeout: _StreamResponse(events)
    )
    result = run_benchmark(
        {
            "prompt": "hello",
            "validation": {"max_chars": 500},
            "models": [
                {**model, "input_cost_per_million": 1, "output_cost_per_million": 2}
            ],
            "repetitions": 1,
            "warmups": 0,
        }
    )
    assert result["decision"]["state"] == "fail"
    assert "api_failure" in json.dumps(result["decision"])
    assert result["models"][0]["summary"]["estimated_cost_usd"] is None


@pytest.mark.parametrize("model", [_GENERIC, {"provider": "zai", "model": "glm-5.3"}])
def test_chat_finish_reason_before_the_usage_chunk_completes(monkeypatch, model):
    _set_chat_keys(monkeypatch)
    events = [
        _chat_delta({"content": "bill"}, "stop"),
        {"choices": [], "usage": _FINAL_USAGE},
    ]
    sample = _run_stream(monkeypatch, model, events)
    assert sample["ok"] is True
    assert sample["output_tokens"] == 2


@pytest.mark.parametrize("empty_on", ["every-chunk", "in-progress-chunks"])
def test_chat_completions_empty_finish_reason_is_no_value(monkeypatch, empty_on):
    last = "" if empty_on == "every-chunk" else "stop"
    events = [_chat_delta({"content": "o"}, ""), _chat_delta({"content": "k"}, last)]
    sample = _run_stream(monkeypatch, _GENERIC, events)
    assert sample["ok"] is (empty_on == "in-progress-chunks")
    if sample["ok"]:
        assert sample["response"] == "ok"
    else:
        assert sample["error"] == INCOMPLETE_STREAM_ERROR


@pytest.mark.parametrize(
    "reason",
    ["MAX_TOKENS", "SAFETY", "RECITATION", "OTHER", "FINISH_REASON_UNSPECIFIED"],
)
def test_gemini_finish_reason_other_than_stop_fails(monkeypatch, reason):
    events = [_gemini_event([{"text": "bill"}], reason)]
    sample = _run_stream(monkeypatch, _GEMINI, events)
    assert sample["ok"] is False
    assert sample["error"] == f"{_STOPPED} (finishReason {reason})"


@pytest.mark.parametrize("route", sorted(_USAGE_ROUTES))
def test_stopped_early_request_keeps_reported_usage(monkeypatch, route):
    model, events = _USAGE_ROUTES[route]
    sample = _run_stream(monkeypatch, model, events)
    assert sample["ok"] is False
    assert sample["input_tokens"] == 100
    assert sample["output_tokens"] == 900


@pytest.mark.parametrize("route", sorted(_USAGE_ROUTES))
def test_stopped_early_request_is_priced_and_fails(monkeypatch, route):
    from llm_preflight.runner import run_benchmark

    model, events = _USAGE_ROUTES[route]
    for name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "CUSTOM_KEY"):
        monkeypatch.setenv(name, "test")
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda request, timeout: _StreamResponse(events)
    )
    result = run_benchmark(
        {
            "prompt": "hello",
            "validation": {"max_chars": 500},
            "models": [
                {**model, "input_cost_per_million": 1, "output_cost_per_million": 2}
            ],
            "repetitions": 1,
            "warmups": 0,
        }
    )
    summary = result["models"][0]["summary"]
    assert result["decision"]["state"] == "fail"
    assert "api_failure" in json.dumps(result["decision"])
    assert summary["estimated_cost_usd"] == pytest.approx(0.0019)
    assert result["cost_confidence"] == "complete"


@pytest.mark.parametrize(
    "reason", ["x" * 41, "bad value", "max_tokens\n", "\x1b[31m", {"a": 1}]
)
def test_stop_reason_error_never_echoes_an_unsafe_value(monkeypatch, reason):
    events = _anthropic_events(_TEXT, stop=reason)
    sample = _run_stream(monkeypatch, _ANTHROPIC, events)
    assert sample["error"] == f"{_STOPPED} (stop_reason unrecognized)"


def test_stop_reason_value_never_becomes_a_retryable_category(monkeypatch):
    calls = []
    events = _anthropic_events(_TEXT, stop="timeout")
    sample = _run_stream(monkeypatch, _ANTHROPIC, events, calls=calls)
    assert sample["failure_category"] == "provider_error"
    assert sample["attempts"] == 1
    assert len(calls) == 1


def test_gemini_finish_reason_before_the_last_chunk_completes(monkeypatch):
    events = [
        _gemini_event([{"text": "bill"}], "STOP"),
        {"usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1}},
    ]
    sample = _run_stream(monkeypatch, _GEMINI, events)
    assert sample["ok"] is True
    assert sample["output_tokens"] == 1


def test_native_chat_tool_call_delta_is_a_failed_request(monkeypatch):
    model = {"provider": "mistral", "model": "m"}
    events = [_chat_delta(_TOOL_DELTA), _chat_delta({}, "stop")]
    sample = _run_stream(monkeypatch, model, events)
    assert sample["ok"] is False
    assert sample["error"] == TOOL_CALL_ERROR


def test_tool_call_response_is_not_retried_by_default(monkeypatch):
    model, events = _TOOL_CASES["generic-only"]
    calls = []
    sample = _run_stream(monkeypatch, model, events, calls=calls)
    assert len(calls) == 1
    assert sample["attempts"] == 1


def test_tool_call_failure_leaves_cost_unknown(monkeypatch):
    model, events = _TOOL_CASES["generic-text-then-call"]
    sample = _run_stream(monkeypatch, model, events)
    assert sample["input_tokens"] is None
    assert sample["output_tokens"] is None


@pytest.mark.parametrize(
    ("model", "events"),
    [
        (_GENERIC, [_chat_delta({"content": "ok"}, "stop")]),
        (_ANTHROPIC, _anthropic_events({"type": "text", "text": "ok"})),
        (_GEMINI, [_gemini_event([{"text": "ok"}], "STOP")]),
    ],
    ids=["generic", "anthropic", "gemini"],
)
def test_declared_tools_are_forwarded_and_a_text_answer_passes(
    monkeypatch, model, events
):
    calls = []
    tools = [{"type": "function", "function": {"name": "lookup"}}]
    sample = _run_stream(
        monkeypatch,
        model,
        events,
        options={"provider_options": {"tools": tools}},
        calls=calls,
    )
    assert sample["ok"] is True
    assert sample["response"] == "ok"
    assert b"lookup" in calls[0].data


@pytest.mark.parametrize(
    "delta",
    [
        {"content": "ok", "tool_calls": []},
        {"content": "ok", "tool_calls": None},
        {"content": "ok", "function_call": None},
    ],
    ids=["empty-list", "null", "function-call-null"],
)
def test_empty_tool_call_fields_are_not_a_tool_call(monkeypatch, delta):
    sample = _run_stream(monkeypatch, _GENERIC, [_chat_delta(delta, "stop")])
    assert sample["ok"] is True
    assert sample["response"] == "ok"


def test_anthropic_server_tool_use_with_text_still_passes(monkeypatch):
    events = _anthropic_events(
        {"type": "server_tool_use", "id": "s", "name": "web_search"},
        {"type": "text", "text": "answer"},
    )
    sample = _run_stream(monkeypatch, _ANTHROPIC, events)
    assert sample["ok"] is True
    assert sample["response"] == "answer"


@pytest.mark.parametrize(
    "validation",
    [
        {"no_markdown": True},
        {"regex": "^.*$"},
        {"max_chars": 500},
        None,
    ],
    ids=["no_markdown", "regex", "max_chars", "no-validation"],
)
@pytest.mark.parametrize("case", ["generic-text-then-call", "generic-only"])
def test_tool_call_response_cannot_pass_a_permissive_validator(
    monkeypatch, case, validation
):
    from llm_preflight.runner import run_benchmark

    model, events = _TOOL_CASES[case]
    for name in ("CUSTOM_KEY",):
        monkeypatch.setenv(name, "test")
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda request, timeout: _StreamResponse(events)
    )
    result = run_benchmark(
        {
            "prompt": "hello",
            **({"validation": validation} if validation else {}),
            "models": [model],
            "repetitions": 1,
            "warmups": 0,
        }
    )
    assert result["decision"]["state"] == "fail"
    assert "api_failure" in json.dumps(result["decision"])
    assert result["models"][0]["summary"]["estimated_cost_usd"] is None


def test_anthropic_tool_use_stop_reason_alone_is_a_failed_request(monkeypatch):
    events = _anthropic_events({"type": "text", "text": "Looking"}, stop="tool_use")
    sample = _run_stream(monkeypatch, _ANTHROPIC, events)
    assert sample["ok"] is False
    assert sample["error"] == TOOL_CALL_ERROR


def test_tool_call_on_a_second_choice_is_a_failed_request(monkeypatch):
    event = {
        "choices": [
            {"index": 0, "delta": {"content": "ok"}},
            {"index": 1, "delta": _TOOL_DELTA},
        ]
    }
    sample = _run_stream(monkeypatch, _GENERIC, [event])
    assert sample["ok"] is False
    assert sample["error"] == TOOL_CALL_ERROR


def test_tool_call_on_a_second_gemini_candidate_is_a_failed_request(monkeypatch):
    event = {
        "candidates": [
            {"content": {"parts": [{"text": "ok"}]}},
            {"content": {"parts": [_CALL_PART]}},
        ]
    }
    sample = _run_stream(monkeypatch, _GEMINI, [event])
    assert sample["ok"] is False
    assert sample["error"] == TOOL_CALL_ERROR


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ({"cache_creation": {"ephemeral_1h_input_tokens": 0}}, False),
        ({"cache_creation": {"ephemeral_1h_input_tokens": 1}}, True),
        ({"cache_creation": {"ephemeral_5m_input_tokens": 9}}, False),
        ({"cache_creation": None}, False),
        ({}, False),
    ],
)
def test_only_nonzero_one_hour_cache_writes_are_flagged(usage, expected):
    from llm_preflight.client import _one_hour_cache_writes

    assert _one_hour_cache_writes(usage) is expected


@pytest.mark.parametrize("extra", [{}, {"adapter": "openai_responses"}])
def test_http_error_body_echoing_unprefixed_key_is_redacted(monkeypatch, extra):
    from llm_preflight.redaction import redact_secrets

    key = "abcdEFGH12345678ijkl"
    monkeypatch.setenv("UNPREFIXED_TEST_KEY", key)
    client = create_client(
        {
            "provider": "openai_compatible",
            "model": "model-a",
            "base_url": "https://api.example.test/v1",
            "api_key_env": "UNPREFIXED_TEST_KEY",
            **extra,
        },
        10,
    )

    def raise_http_error(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            401,
            "unauthorized",
            {},
            io.BytesIO(f"Incorrect API key provided: {key}".encode()),
        )

    monkeypatch.setattr("urllib.request.urlopen", raise_http_error)
    monkeypatch.setattr(
        "llm_preflight.client.open_public_url",
        lambda r, timeout: raise_http_error(r, timeout),
    )
    sample = client.run("hello", {})

    assert sample["ok"] is False
    assert key not in sample["error"]
    assert redact_secrets(sample["error"]) == (
        "HTTP 401: Incorrect API key provided: [REDACTED]"
    )


def _responses_reply(monkeypatch, payload):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, *_args):
            return json.dumps(payload).encode()

    monkeypatch.setenv("CUSTOM_KEY", "test")
    monkeypatch.setattr("urllib.request.urlopen", lambda *_a, **_k: FakeResponse())


RESPONSES_ROUTE = {
    "provider": "other",
    "model": "model-a",
    "adapter": "openai_responses",
    "base_url": "https://api.example.com/v1",
    "api_key_env": "CUSTOM_KEY",
}


@pytest.mark.parametrize("text", ["", "pass"])
@pytest.mark.parametrize(
    "item_type",
    [
        "function_call",
        "custom_tool_call",
        "computer_call",
        "local_shell_call",
        "shell_call",
        "apply_patch_call",
        "mcp_approval_request",
        "tool_search_call",
    ],
)
def test_responses_tool_item_is_an_error_never_a_text_pass(
    monkeypatch, item_type, text
):
    output = [
        {
            "type": item_type,
            "name": "lookup",
            "arguments": "{}",
            "execution": "client",
        }
    ]
    if text:
        output.insert(
            0,
            {"type": "message", "content": [{"type": "output_text", "text": text}]},
        )
    _responses_reply(monkeypatch, {"status": "completed", "output": output})
    sample = create_client(RESPONSES_ROUTE, 10).run("hello", {})

    assert sample["ok"] is False
    assert sample["error"] == TOOL_CALL_ERROR
    assert sample["failure_category"] == "provider_error"
    assert sample["attempts"] == 1
    assert sample["input_tokens"] is None
    assert sample["output_tokens"] is None


@pytest.mark.parametrize(
    "item",
    [
        {"type": "web_search_call", "status": "completed"},
        {
            "type": "shell_call",
            "environment": {"type": "container_reference"},
        },
        {"type": "tool_search_call", "execution": "server"},
    ],
)
def test_responses_hosted_tool_item_with_text_still_passes_for_hosted_items(
    monkeypatch, item
):
    output = [
        item,
        {"type": "message", "content": [{"type": "output_text", "text": "pass"}]},
    ]
    _responses_reply(monkeypatch, {"status": "completed", "output": output})
    sample = create_client(RESPONSES_ROUTE, 10).run("hello", {})

    assert sample["ok"] is True
    assert sample["response"] == "pass"


@pytest.mark.parametrize("kind", [["function_call"], {"a": 1}, None, 7])
def test_responses_malformed_item_type_is_ignored_not_a_crash(monkeypatch, kind):
    output = [
        {"type": kind},
        {"type": "message", "content": [{"type": "output_text", "text": "pass"}]},
    ]
    _responses_reply(monkeypatch, {"status": "completed", "output": output})
    sample = create_client(RESPONSES_ROUTE, 10).run("hello", {})

    assert sample["ok"] is True


def test_responses_hosted_tool_item_with_text_still_passes(monkeypatch):
    output = [
        {"type": "web_search_call", "status": "completed"},
        {"type": "message", "content": [{"type": "output_text", "text": "pass"}]},
    ]
    _responses_reply(monkeypatch, {"status": "completed", "output": output})
    sample = create_client(RESPONSES_ROUTE, 10).run("hello", {})

    assert sample["ok"] is True
    assert sample["response"] == "pass"


def test_responses_route_forwards_tools_for_a_non_openai_provider():
    options = {"provider_options": {"tools": [{"type": "function"}]}}
    validate_native_request_options(RESPONSES_ROUTE, options)
    body = create_client(RESPONSES_ROUTE, 10).body("hello", options)

    assert body["tools"] == [{"type": "function"}]


def test_responses_route_keeps_other_options_for_a_non_openai_provider():
    body = create_client(RESPONSES_ROUTE, 10).body(
        "hello", {"provider_options": {"truncation": "auto"}}
    )

    assert body["truncation"] == "auto"


@pytest.mark.parametrize(
    "model,accepted",
    [
        ("gemini-4-hydrogen", True),
        ("gemini-4-neon", True),
        ("gemini-helium", True),
        ("gemini-4-argon", False),
        ("gemini-4-carbon", False),
    ],
)
def test_gemini_4_xhigh_thinking_by_model(model, accepted):
    client = create_client({"provider": "gemini", "model": model}, 10)
    options = {
        "provider_options": {
            "gemini": {
                "generationConfig": {"thinkingConfig": {"thinkingLevel": "XHIGH"}}
            }
        }
    }
    if accepted:
        body = client.body("hello", options)
        assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "XHIGH"}
    else:
        with pytest.raises(ValueError, match="thinkingLevel"):
            client.body("hello", options)


@pytest.mark.parametrize("level", ["MINIMAL", "xhigh", "EXTREME"])
def test_gemini_4_neon_rejects_unsupported_thinking_levels(level):
    client = create_client({"provider": "gemini", "model": "gemini-4-neon"}, 10)
    options = {
        "provider_options": {
            "gemini": {"generationConfig": {"thinkingConfig": {"thinkingLevel": level}}}
        }
    }
    with pytest.raises(ValueError, match="thinkingLevel"):
        client.body("hello", options)


def test_gemini_helium_accepts_minimal_thinking_and_drops_sampling():
    client = create_client({"provider": "gemini", "model": "gemini-helium"}, 10)
    options = {
        "temperature": 0.2,
        "provider_options": {
            "gemini": {
                "generationConfig": {"thinkingConfig": {"thinkingLevel": "MINIMAL"}}
            }
        },
    }
    body = client.body("hello", options)
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "MINIMAL"}
    assert "temperature" not in body["generationConfig"]


def _mistral_large_4_config(model, request):
    return {
        "prompt": "ok",
        "models": [{"provider": "mistral", "model": model}],
        "repetitions": 1,
        "warmups": 0,
        "max_requests": 1,
        "max_estimated_cost_usd": 1,
        "request": {"max_output_tokens": 1, "retry": {"max_attempts": 1}, **request},
    }


@pytest.mark.parametrize("model", ["mistral-large-4", "mistral-large-4-0"])
@pytest.mark.parametrize(
    "request_options",
    [
        {"temperature": 0},
        {"temperature": 0.0},
        {"temperature": 0, "provider_options": {"mistral": {"top_p": 0.95}}},
        {"temperature": 0, "provider_options": {"mistral": {"top_p": True}}},
        {"provider_options": {"mistral": {"temperature": 0}}},
        {"temperature": 0.7, "provider_options": {"mistral": {"temperature": 0}}},
    ],
)
@pytest.mark.parametrize("surface", ["wire", "budget", "doctor"])
def test_native_mistral_large_4_refuses_greedy_sampling_without_top_p_one(
    monkeypatch, model, request_options, surface
):
    from llm_preflight.doctor import doctor_report
    from llm_preflight.plan import check_budget

    config = _mistral_large_4_config(model, request_options)
    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    if surface == "doctor":
        report = doctor_report(config)
        assert report["ok"] is False
        assert any("top_p" in check["message"] for check in report["checks"])
    else:
        with pytest.raises(ValueError, match="top_p"):
            if surface == "budget":
                check_budget(config)
            else:
                create_client(config["models"][0], 10).body("ok", config["request"])


@pytest.mark.parametrize("scope", ["mistral", "all"])
@pytest.mark.parametrize("top_p", [1, 1.0])
def test_native_mistral_large_4_accepts_greedy_sampling_with_top_p_one(
    monkeypatch, scope, top_p
):
    from llm_preflight.plan import check_budget

    config = _mistral_large_4_config(
        "mistral-large-4-0",
        {"temperature": 0, "provider_options": {scope: {"top_p": top_p}}},
    )
    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    body = create_client(config["models"][0], 10).body("ok", config["request"])
    assert body["temperature"] == 0
    assert body["top_p"] == top_p
    check_budget(config)


@pytest.mark.parametrize(
    "request_options", [{}, {"temperature": 0.7}, {"temperature": False}]
)
def test_native_mistral_large_4_non_greedy_request_is_unchanged(request_options):
    config = _mistral_large_4_config("mistral-large-4-0", request_options)
    body = create_client(config["models"][0], 10).body("ok", config["request"])
    assert "top_p" not in body
    assert body.get("temperature") == request_options.get("temperature")


@pytest.mark.parametrize(
    "request_options",
    [
        {"temperature": 0},
        {"temperature": 0, "provider_options": {"mistral": {"top_p": 0.9}}},
    ],
)
def test_mistral_large_4_refusal_names_every_remedy(request_options):
    model = {"provider": "mistral", "model": "mistral-large-4-0"}
    with pytest.raises(ValueError) as error:
        validate_native_request_options(model, request_options)
    message = str(error.value)
    assert "provider_options.mistral.top_p to 1" in message
    assert "omit temperature" in message
    assert "built-in tests" in message
    assert "run request" in message
    assert "remove the low-latency/structured preset" not in message


def _mistral_dry_run(monkeypatch, tmp_path, capsys, config, *extra):
    import sys

    if extra:
        config = {
            k: v
            for k, v in config.items()
            if k not in {"max_requests", "max_estimated_cost_usd"}
        }

    from llm_preflight import cli

    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(path), *extra, "--dry-run"])
    try:
        cli.main()
    except SystemExit as stop:
        code = stop.code or 0
    else:
        code = 0
    return code, capsys.readouterr().err


@pytest.mark.parametrize("model", ["mistral-large-4", "mistral-large-4-0"])
@pytest.mark.parametrize(
    "tests",
    [
        "structured-output-check",
        "strict-json-extraction",
        "code-patch-summary",
        "source-grounded-quiz",
        "agent-smoke",
    ],
)
def test_native_mistral_large_4_builtin_structured_tests_run_with_top_p_one(
    monkeypatch, tmp_path, capsys, model, tests
):
    config = _mistral_large_4_config(
        model, {"provider_options": {"mistral": {"top_p": 1}}}
    )
    code, err = _mistral_dry_run(
        monkeypatch, tmp_path, capsys, config, "--tests", tests
    )
    assert code == 0, err


@pytest.mark.parametrize(
    "provider_options",
    [{}, {"mistral": {"top_p": 0.9}}, {"all": {"top_p": 1}}, {"mistral": {}}],
)
def test_native_mistral_large_4_builtin_tests_still_refused_without_top_p_one(
    monkeypatch, tmp_path, capsys, provider_options
):
    config = _mistral_large_4_config(
        "mistral-large-4", {"provider_options": provider_options}
    )
    code, err = _mistral_dry_run(
        monkeypatch, tmp_path, capsys, config, "--tests", "agent-smoke"
    )
    assert code == 2
    assert "top_p" in err
    assert "built-in tests" in err


@pytest.mark.parametrize(
    "request_options, top_level",
    [
        ({"provider_options": {"mistral": {"top_p": 1}}}, {}),
        ({"temperature": 0, "provider_options": {"mistral": {"top_p": 1}}}, {}),
        ({}, {}),
        ({"temperature": 0.7}, {}),
        ({"provider_options": {"mistral": {"top_p": 1}}}, {"presets": ["structured"]}),
        (
            {"provider_options": {"mistral": {"top_p": 1}}},
            {"presets": ["low-latency"]},
        ),
    ],
)
def test_native_mistral_large_4_remedies_in_message_pass(
    monkeypatch, tmp_path, capsys, request_options, top_level
):
    config = {
        **_mistral_large_4_config("mistral-large-4-0", request_options),
        **top_level,
    }
    code, err = _mistral_dry_run(monkeypatch, tmp_path, capsys, config)
    assert code == 0, err


@pytest.mark.parametrize("tests", ["structured-output-check", "agent-smoke"])
def test_other_mistral_model_keeps_builtin_tests(monkeypatch, tmp_path, capsys, tests):
    config = _mistral_large_4_config("mistral-medium-3", {})
    code, err = _mistral_dry_run(
        monkeypatch, tmp_path, capsys, config, "--tests", tests
    )
    assert code == 0, err


@pytest.mark.parametrize("provider_options", ["x", [1], 5])
def test_native_mistral_large_4_builtin_tests_refuse_non_object_provider_options(
    monkeypatch, tmp_path, capsys, provider_options
):
    from llm_preflight.doctor import doctor_report

    config = _mistral_large_4_config(
        "mistral-large-4", {"provider_options": provider_options}
    )
    code, err = _mistral_dry_run(
        monkeypatch, tmp_path, capsys, config, "--tests", "agent-smoke"
    )
    assert code == 2
    assert "'request.provider_options' must be an object" in err
    report = doctor_report({**config, "profiles": "agent-smoke"})
    assert report["ok"] is False
    assert any("top_p" in check["message"] for check in report["checks"])


_PROMPT_OVERRIDE_ROUTES = [
    ({"provider": "openai", "model": "gpt-4.1"}, "openai", ["model", "messages"]),
    (
        {"provider": "openrouter", "model": "vendor/model"},
        "openrouter",
        ["model", "messages", "prompt", "models", "preset"],
    ),
    (
        {
            "provider": "openrouter",
            "model": "vendor/model",
            "adapter": "openai_responses",
        },
        "openai",
        ["models", "preset"],
    ),
    ({"provider": "xai", "model": "grok-4.7"}, "xai", ["model", "messages"]),
    (
        {"model": "local", "base_url": "https://example.com/v1"},
        "openai_compatible",
        ["model", "messages"],
    ),
    (
        {"provider": "xai", "model": "grok-4.7", "adapter": "openai_responses"},
        "openai",
        ["model", "input", "instructions", "prompt"],
    ),
    (
        {"provider": "anthropic", "model": "claude-opus-5-5"},
        "anthropic",
        ["model", "messages", "system"],
    ),
    # Models held to fixed request settings still refuse the override.
    ({"provider": "anthropic", "model": "claude-opus-5-6"}, "anthropic", ["system"]),
    ({"provider": "openai", "model": "gpt-6.1-sol"}, "openai", ["prompt"]),
    (
        {"provider": "gemini", "model": "gemini-4-argon"},
        "gemini",
        ["model", "contents", "systemInstruction", "system_instruction"],
    ),
    (
        {"provider": "gemini", "model": "gemini-3.6-flash"},
        "gemini",
        ["model", "contents", "systemInstruction", "system_instruction"],
    ),
]


@pytest.mark.parametrize(
    ("model", "section", "field"),
    [
        (model, section, field)
        for model, section, fields in _PROMPT_OVERRIDE_ROUTES
        for field in fields
    ],
)
@pytest.mark.parametrize("scope", ["flat", "provider", "all"])
@pytest.mark.parametrize("surface", ["wire", "budget", "doctor"])
def test_provider_options_cannot_replace_the_planned_model_or_prompt(
    model, section, field, scope, surface
):
    from llm_preflight.doctor import doctor_report
    from llm_preflight.plan import check_budget

    raw = {field: "other"}
    overrides = (
        raw if scope == "flat" else {section if scope == "provider" else scope: raw}
    )
    request = {"max_output_tokens": 32768, "provider_options": overrides}
    config = {"prompt": "ok", "models": [model], "request": request}

    if surface == "doctor":
        report = doctor_report(config)
        assert report["ok"] is False
        assert any("use models" in check["message"] for check in report["checks"])
        return
    with pytest.raises(ValueError, match="use models"):
        if surface == "budget":
            check_budget(config)
        else:
            create_client(model, 10).body("ok", request)


@pytest.mark.parametrize("extra", [["--dry-run"], []])
def test_prompt_override_on_one_model_stops_the_run_before_any_request(
    tmp_path, monkeypatch, capsys, extra
):
    from llm_preflight.cli import main

    config = tmp_path / "bench.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "ok",
                "models": [
                    {"provider": "openai", "model": "gpt-4.1"},
                    {"provider": "anthropic", "model": "claude-opus-5-5"},
                ],
                "request": {
                    "provider_options": {"anthropic": {"model": "claude-fable-5-2"}}
                },
            }
        )
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    sent = []
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda *args, **kwargs: sent.append(args)
    )
    monkeypatch.setattr(
        "llm_preflight.client.open_public_url",
        lambda *args, **kwargs: sent.append(args),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv", ["llm-preflight", str(config), "--no-env-file", *extra]
    )

    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 2
    assert "use models" in capsys.readouterr().err
    assert sent == []


def _qwen_summary(monkeypatch, model_id, details):
    from llm_preflight.metrics import summarize
    from llm_preflight.pricing import apply_public_pricing

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def readline(self, size=-1):
            self._lines = getattr(self, "_lines", None) or iter(self)
            return next(self._lines, b"")

        def __iter__(self):
            event = {
                "choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 3000,
                    "prompt_tokens_details": details,
                    "completion_tokens": 20,
                },
            }
            return iter([f"data: {json.dumps(event)}\n".encode()])

    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    monkeypatch.setattr("urllib.request.urlopen", lambda *_a, **_k: Response())
    client = create_client({"provider": "qwen", "model": model_id}, 10)
    sample = client.run("hi", {"retry": {"max_attempts": 1}})
    assert sample["ok"] is True
    return sample, summarize([sample], apply_public_pricing(client.model))


def test_qwen_cache_creation_tokens_make_cost_unknown(monkeypatch):
    sample, summary = _qwen_summary(
        monkeypatch, "qwen3.7-plus", {"cache_creation_input_tokens": 2156}
    )

    assert sample["cache_write_input_tokens"] == 2156
    assert summary["estimated_cost_usd"] is None


def test_qwen4_cache_writes_are_not_counted_twice(monkeypatch):
    sample, summary = _qwen_summary(
        monkeypatch,
        "qwen4-max",
        {"cache_write_tokens": 2156, "cache_creation_input_tokens": 2156},
    )

    assert sample["cache_write_input_tokens"] == 2156
    assert summary["cache_write_input_tokens"] == 2156


def test_qwen_null_cache_write_field_does_not_hide_the_other(monkeypatch):
    sample, summary = _qwen_summary(
        monkeypatch,
        "qwen3.7-plus",
        {"cache_write_tokens": None, "cache_creation_input_tokens": 2156},
    )

    assert sample["cache_write_input_tokens"] == 2156
    assert summary["estimated_cost_usd"] is None


_ADAPTERS = {
    "compatible": {"provider": "openai", "model": "gpt-4.1-mini"},
    "native": {"provider": "mistral", "model": "mistral-small-latest"},
    "foundry": {
        "provider": "foundry",
        "model": "my-deployment",
        "base_url": "https://r.services.ai.azure.com/openai/v1",
    },
    "cohere": {"provider": "cohere", "model": "command-a"},
    "zai": {"provider": "zai", "model": "glm-5.3"},
    "anthropic": {"provider": "anthropic", "model": "claude-sonnet-5-5"},
    "gemini": {"provider": "gemini", "model": "gemini-4-argon"},
    "responses": {
        "provider": "openai",
        "model": "gpt-4.1-mini",
        "adapter": "openai_responses",
    },
}


def _adapter_client(monkeypatch, adapter, **model):
    client = create_client({**_ADAPTERS[adapter], **model}, 10)
    monkeypatch.setenv(client.model["api_key_env"], "test-key-0123456789")
    return client


@pytest.mark.parametrize("adapter", _ADAPTERS)
def test_every_adapter_retries_the_same_way(monkeypatch, adapter):
    def overloaded(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 503, "busy", {}, io.BytesIO(b"overloaded")
        )

    delays = []
    monkeypatch.setattr("urllib.request.urlopen", overloaded)
    monkeypatch.setattr("llm_preflight.client.time.sleep", delays.append)

    sample = _adapter_client(monkeypatch, adapter).run(
        "Charged twice",
        {
            "retry": {
                "max_attempts": 3,
                "initial_delay_seconds": 1,
                "backoff_multiplier": 3,
                "jitter_seconds": 0,
            }
        },
    )

    assert sample["ok"] is False
    assert sample["error"] == "HTTP 503: overloaded"
    assert sample["attempts"] == 3
    assert sample["retry_count"] == 2
    assert sample["retry_reasons"] == ["transient_provider"] * 2
    assert sample["failure_category"] == "transient_provider"
    assert delays == [1, 3]


_CHAT_MALFORMED = [
    {"choices": ["not-an-object"]},
    {"choices": {"first": {}}},
    {"choices": [{"delta": "text"}]},
    {"choices": [], "usage": "many"},
]
_MALFORMED_CHUNKS = {
    "compatible": [*_CHAT_MALFORMED, {"usage": {"prompt_tokens_details": "x"}}],
    "native": _CHAT_MALFORMED,
    "foundry": _CHAT_MALFORMED,
    "zai": _CHAT_MALFORMED,
    "cohere": [{"type": "content-delta", "delta": "text"}, "text"],
    "anthropic": [
        {"type": "message_delta", "delta": "text"},
        {"type": "message_start", "message": "text"},
        {"type": "content_block_delta", "delta": ["text"]},
        {"type": "message_delta", "usage": "many"},
    ],
    "gemini": [
        {"candidates": ["not-an-object"]},
        {"candidates": {"first": {}}},
        {"candidates": [{"content": "text"}]},
        {"candidates": [{"content": {"parts": ["text"]}}]},
        {"usageMetadata": "many"},
    ],
}


class _RawResponse(_StreamResponse):
    """One stream line or whole reply body, sent as written."""

    def __init__(self, body):
        self.body = body

    def read(self, size=-1):
        return self.body

    def __iter__(self):
        return iter([b"data: " + self.body + b"\n"])


@pytest.mark.parametrize(
    ("adapter", "body"),
    [
        (adapter, json.dumps(chunk).encode())
        for adapter, chunks in _MALFORMED_CHUNKS.items()
        for chunk in chunks
    ]
    + [(adapter, b"[" * 100_000) for adapter in _ADAPTERS],
)
def test_malformed_chunk_is_a_failed_request(monkeypatch, adapter, body):
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda request, timeout: _RawResponse(body)
    )

    sample = _adapter_client(monkeypatch, adapter).run(
        "Charged twice", {"retry": {"max_attempts": 1}}
    )

    assert sample["ok"] is False
    assert sample["failure_category"] == "provider_error"
    assert sample["error"]


_HEADER_SECRET = "hdr-7f3a9c1e5b2d4a68"  # pragma: allowlist secret
_PATH_SECRET = "pathtok-91c4e7a2b8f05d36"  # pragma: allowlist secret
_KEY = "test-key-0123456789"


def _secret_client(monkeypatch, adapter):
    base_url = f"https://gateway.example.test/{_PATH_SECRET}/openai/v1"
    return _adapter_client(
        monkeypatch,
        adapter,
        base_url=base_url,
        headers={"X-Gateway-Pass": f"Token {_HEADER_SECRET}"},
    )


@pytest.mark.parametrize("adapter", ["compatible", "responses"])
@pytest.mark.parametrize(
    "echo",
    [
        f"bad header Token {_HEADER_SECRET}",
        f"unknown pass {_HEADER_SECRET}",
        f"no route /{_PATH_SECRET}/openai/v1/chat/completions",
        "x" * 1990 + _KEY,
        "x" * 1990 + _HEADER_SECRET,
    ],
    ids=["header", "header-token", "path", "cut-key", "cut-header"],
)
def test_saved_error_keeps_no_secret(monkeypatch, adapter, echo):
    def refuse(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 400, "bad", {}, io.BytesIO(echo.encode())
        )

    monkeypatch.setattr("urllib.request.urlopen", refuse)

    error = _secret_client(monkeypatch, adapter).run(
        "Charged twice", {"retry": {"max_attempts": 1}}
    )["error"]

    assert error.startswith("HTTP 400: ")
    for secret in (_KEY, _HEADER_SECRET, _PATH_SECRET):
        assert secret[:8] not in error


def test_saved_transport_error_keeps_no_secret(monkeypatch):
    def refuse(request, timeout):
        raise ValueError(f"Invalid header value b'Token {_HEADER_SECRET}'")

    monkeypatch.setattr("urllib.request.urlopen", refuse)

    error = _secret_client(monkeypatch, "compatible").run(
        "Charged twice", {"retry": {"max_attempts": 1}}
    )["error"]

    assert error == "Invalid header value b'[REDACTED]'"


@pytest.mark.parametrize(
    ("query", "echo"),
    [
        ("sig=qrytok%2F5e1d8c2a9b%3D", "sig=qrytok%2F5e1d8c2a9b%3D"),
        ("sig=qrytok%2F5e1d8c2a9b%3D", "bad sig qrytok/5e1d8c2a9b="),
        ("sig=qrytok+5e1d8c2a9b", "sig=qrytok+5e1d8c2a9b"),
        ("sig=qrytok+5e1d8c2a9b", "bad sig qrytok 5e1d8c2a9b"),
        ("qrytok%2F5e1d8c2a9b", "no route ?qrytok%2F5e1d8c2a9b"),
    ],
    ids=["encoded", "decoded", "plus", "plus-decoded", "no-name"],
)
def test_saved_error_keeps_no_query_token(monkeypatch, query, echo):
    def refuse(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 400, "bad", {}, io.BytesIO(echo.encode())
        )

    monkeypatch.setattr("urllib.request.urlopen", refuse)
    client = _adapter_client(
        monkeypatch,
        "compatible",
        base_url=f"https://gateway.example.test/v1?{query}",
    )

    error = client.run("Charged twice", {"retry": {"max_attempts": 1}})["error"]

    assert error.startswith("HTTP 400: ")
    assert "5e1d8c2a9b" not in error  # pragma: allowlist secret


_ESCAPED_HEADER = "Basic aW52ZW50ZWQ6cGFzcw=="  # pragma: allowlist secret
_SLASH_HEADER = "hdrtok/5e1d+8c2a9b"  # pragma: allowlist secret


def _refused_error(monkeypatch, echo, **model):
    def refuse(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 400, "bad", {}, io.BytesIO(echo.encode())
        )

    monkeypatch.setattr("urllib.request.urlopen", refuse)
    client = _adapter_client(monkeypatch, "compatible", **model)
    error = client.run("Charged twice", {"retry": {"max_attempts": 1}})["error"]
    assert error.startswith("HTTP 400: ")
    return error


@pytest.mark.parametrize(
    ("header", "echo"),
    [
        (_ESCAPED_HEADER, r"Basic aW52ZW50ZWQ6cGFzcw\u003d\u003d"),
        (_ESCAPED_HEADER, "aW52ZW50ZWQ6cGFzcw%3d%3D"),
        (_SLASH_HEADER, r"hdrtok\/5e1d+8c2a9b"),
        (_SLASH_HEADER, r"hdrtok/5e1d\u002B8c2a9b"),
        (_SLASH_HEADER, r"hdrtok\\/5e1d\\u002b8c2a9b"),
        (_SLASH_HEADER, "hdrtok%2f5e1d%2B8c2a9b"),
        ('hdr"tok\\5e1d8c2a9b', r"hdr\"tok\\5e1d8c2a9b"),
        ("hdr\ttok 5e1d8c2a9b", r"hdr\ttok+5e1d8c2a9b"),
        ("hdrtök-5e1d8c2a9b", r"hdrt\u00f6k-5e1d8c2a9b"),
        ("hdrtök-5e1d8c2a9b", "hdrt%C3%B6k-5e1d8c2a9b"),
        ("hdrtök-5e1d8c2a9b", r"hdrt\xc3\xb6k-5e1d8c2a9b"),
        ("hdrtök-5e1d8c2a9b", r"hdrt\xf6k-5e1d8c2a9b"),
        ("hdr\U0001f511tok-5e1d8c2a9b", r"hdr\ud83d\udd11tok-5e1d8c2a9b"),
    ],
)
def test_saved_error_keeps_no_escaped_secret(monkeypatch, header, echo):
    error = _refused_error(monkeypatch, f"bad {echo} end", headers={"X-Pass": header})

    assert error == "HTTP 400: bad [REDACTED] end"


@pytest.mark.parametrize(
    ("query", "echo"),
    [
        ("sig=qrytok/5e1d8c2a9b", "qrytok%2F5e1d8c2a9b"),
        ("sig=qrytok%2F5e1d8c2a9b", "qrytok%2f5e1d8c2a9b"),
    ],
)
def test_saved_error_keeps_no_re_encoded_query_token(monkeypatch, query, echo):
    error = _refused_error(
        monkeypatch,
        f"bad {echo} end",
        base_url=f"https://gateway.example.test/v1?{query}",
    )

    assert error == "HTTP 400: bad [REDACTED] end"


@pytest.mark.parametrize(
    ("header", "seen"),
    [
        (_SLASH_HEADER, "hdrtok\\"),
        (_SLASH_HEADER, r"hdrtok\/5e1d\u00"),
        (_SLASH_HEADER, "hdrtok%2F5e1d%2"),
        (_SLASH_HEADER, r"hdrtok/5e1d\u002B8c2a"),
        ("hdrtök-5e1d8c2a9b", "hdrt%C3"),
        ("hdrtök-5e1d8c2a9b", r"hdrt\xc3"),
        ("hdr\U0001f511tok-5e1d8c2a9b", r"hdr\ud83d"),
    ],
)
def test_saved_error_keeps_no_part_of_a_cut_escaped_secret(monkeypatch, header, seen):
    # The provider's reply is read up to 2,000 bytes, which `seen` ends.
    echo = "x" * (2000 - len(seen)) + seen + "rest of the reply"

    error = _refused_error(monkeypatch, echo, headers={"X-Pass": header})

    assert "hdr" not in error


def test_headers_that_are_not_an_object_are_a_failed_request(monkeypatch):
    client = _adapter_client(monkeypatch, "compatible", headers=["X-Pass: value"])

    sample = client.run("Charged twice", {"retry": {"max_attempts": 1}})

    assert sample["ok"] is False
    assert sample["failure_category"] == "provider_error"


@pytest.mark.parametrize(
    "fault",
    [
        http.client.InvalidURL(f"URL can't contain spaces '/{_PATH_SECRET} x/chat'"),
        http.client.IncompleteRead(b""),
    ],
    ids=["invalid-url", "cut-body"],
)
def test_an_http_client_fault_is_a_failed_request(monkeypatch, fault):
    def refuse(request, timeout):
        raise fault

    monkeypatch.setattr("urllib.request.urlopen", refuse)

    sample = _secret_client(monkeypatch, "compatible").run(
        "Charged twice", {"retry": {"max_attempts": 1}}
    )

    assert sample["ok"] is False
    assert sample["failure_category"] == "provider_error"
    assert _PATH_SECRET not in sample["error"]


@pytest.mark.parametrize(
    "fault",
    [http.client.IncompleteRead(b"over"), TimeoutError(), ConnectionResetError()],
    ids=["cut", "timeout", "reset"],
)
def test_an_unreadable_error_body_keeps_the_status_and_retries(monkeypatch, fault):
    class Body(io.BytesIO):
        def read(self, *args):
            raise fault

    def overloaded(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 503, "busy", {}, Body())

    monkeypatch.setattr("urllib.request.urlopen", overloaded)
    monkeypatch.setattr("llm_preflight.client.time.sleep", lambda seconds: None)

    sample = _adapter_client(monkeypatch, "compatible").run(
        "Charged twice", {"retry": {"max_attempts": 2}}
    )

    assert sample["error"] == "HTTP 503: "
    assert sample["failure_category"] == "transient_provider"
    assert sample["retry_reasons"] == ["transient_provider"]


def test_saved_error_masks_an_eight_character_header_value(monkeypatch):
    error = _refused_error(
        monkeypatch, "bad hdr-4c2e end", headers={"X-Pass": "hdr-4c2e"}
    )

    assert error == "HTTP 400: bad [REDACTED] end"


def test_saved_error_cut_without_a_secret_keeps_its_whole_text(monkeypatch):
    # 2,000 bytes is all that is read, and "h" is how the header value begins.
    echo = "the header is wrong " + "x" * 1980

    error = _refused_error(monkeypatch, echo, headers={"X-Pass": "hdr-4c2e8a1f"})

    assert error == f"HTTP 400: {echo}"


@pytest.mark.parametrize("provider", [*sorted(PROVIDER_DEFAULTS), "openai_compatible"])
def test_unsupported_provider_allows_every_name_the_live_client_knows(provider):
    assert unsupported_provider({"provider": provider, "model": "m"}) is None


@pytest.mark.parametrize(
    "provider",
    sorted(p for p, d in PROVIDER_DEFAULTS.items() if "base_url" not in d),
)
def test_every_default_provider_has_a_route_or_a_route_check(provider):
    with pytest.raises(ValueError, match="base_url"):
        validate_native_request_options({"provider": provider, "model": "m"}, {})


@pytest.mark.parametrize("adapter", [{}, {"adapter": "openai_responses"}])
def test_unsupported_provider_agrees_with_the_live_client(adapter):
    model = {
        "provider": "other",
        "model": "m",
        "base_url": "https://api.example.com/v1",
        **adapter,
    }
    try:
        create_client(model, 10)
        refused = None
    except ValueError as exc:
        refused = str(exc)

    message = unsupported_provider(model)

    assert (message is None) is (refused is None) is bool(adapter)
    if message:
        assert message.startswith("unsupported provider 'other'")
        assert refused.startswith("unsupported provider 'other'")


def _oversized_usage_events(route, stop, field, count):
    """One route's usage events, with one count replaced by `count`."""
    build, path = {
        ("anthropic", "input"): (_anthropic_usage_events, (0, "message", "usage")),
        ("anthropic", "output"): (_anthropic_usage_events, (-2, "usage")),
        ("chat", "input"): (_chat_usage_events, (-1, "usage")),
        ("chat", "output"): (_chat_usage_events, (-1, "usage")),
        ("gemini", "input"): (_gemini_usage_events, (-1, "usageMetadata")),
        ("gemini", "output"): (_gemini_usage_events, (-1, "usageMetadata")),
    }[route, field]
    key = {
        "anthropic": ("input_tokens", "output_tokens"),
        "chat": ("prompt_tokens", "completion_tokens"),
        "gemini": ("promptTokenCount", "candidatesTokenCount"),
    }[route][field == "output"]
    events = build(stop)
    usage = events
    for step in path:
        usage = usage[step]
    usage[key] = count
    return events


_STOPS = {
    "anthropic": ("end_turn", "max_tokens"),
    "chat": ("stop", "length"),
    "gemini": ("STOP", "MAX_TOKENS"),
}


@pytest.mark.parametrize("count", [10**308, 10**400], ids=["1e308", "1e400"])
@pytest.mark.parametrize("cut", [False, True], ids=["complete", "cut"])
@pytest.mark.parametrize("field", ["input", "output"])
@pytest.mark.parametrize("route", sorted(_USAGE_ROUTES))
def test_oversized_token_count_is_unknown_usage(monkeypatch, route, field, cut, count):
    from llm_preflight.reporting import (
        console_report,
        render_job_summary,
        render_report_html,
        report,
    )
    from llm_preflight.runner import run_benchmark

    model = _USAGE_ROUTES[route][0]
    events = _oversized_usage_events(route, _STOPS[route][cut], field, count)
    sample = _run_stream(monkeypatch, model, events)
    assert sample[f"{field}_tokens"] == count

    result = run_benchmark(
        {
            "prompt": "hello",
            "validation": {"max_chars": 500},
            "models": [
                {**model, "input_cost_per_million": 1, "output_cost_per_million": 2}
            ],
            "repetitions": 1,
            "warmups": 0,
        }
    )
    result = json.loads(json.dumps(result, allow_nan=False))
    for render in (report, console_report, render_job_summary, render_report_html):
        assert render(result)
    assert result["models"][0]["summary"]["estimated_cost_usd"] is None
    assert result["decision"]["state"] == ("fail" if cut else "inconclusive")


@pytest.mark.parametrize(
    "count", [10**400, 10**308, 1.5, -1], ids=["1e400", "1e308", "fraction", "negative"]
)
def test_anthropic_later_invalid_input_count_is_not_priced_as_the_earlier_one(
    monkeypatch, count
):
    from llm_preflight.runner import run_benchmark

    events = _anthropic_usage_events("end_turn")
    events[-2]["usage"] = {"input_tokens": count, "output_tokens": 9}
    sample = _run_stream(monkeypatch, _ANTHROPIC, events)
    assert sample["input_tokens"] == count

    result = run_benchmark(
        {
            "prompt": "hello",
            "validation": {"max_chars": 500},
            "models": [
                {
                    **_ANTHROPIC,
                    "input_cost_per_million": 1,
                    "output_cost_per_million": 2,
                }
            ],
            "repetitions": 1,
            "warmups": 0,
        }
    )
    assert result["models"][0]["summary"]["estimated_cost_usd"] is None
    assert result["decision"]["state"] == "inconclusive"


_OPENROUTER_REPLIES = {
    None: [{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}],
    "anthropic": [
        {"type": "content_block_delta", "delta": {"text": "ok"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
        {"type": "message_stop"},
    ],
}


def _sent_body(monkeypatch, shape=None, provider_options=None, **model):
    """The body an OpenRouter route posts, on the Chat, Responses or Messages shape."""
    if shape == "openai_responses":  # one JSON object, not a stream
        reply = json.dumps({"status": "completed", "output_text": "ok"}).encode()
    else:
        events = _OPENROUTER_REPLIES[shape]
        reply = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
    sent = []

    def transport(request, timeout):
        sent.append(json.loads(request.data))
        return io.BytesIO(reply)

    monkeypatch.setattr("llm_preflight.client.open_public_url", transport)
    route = {"provider": "openrouter", "model": "vendor/model", "api_key_env": None}
    if shape == "openai_responses":
        route["adapter"] = shape
    elif shape == "anthropic":
        route.update(provider=shape, base_url="https://openrouter.ai/api/v1")
    options = {"provider_options": provider_options or {}}
    before = json.dumps(options)
    sample = create_client({**route, **model}, 10).run("hi", options)
    assert sample["ok"], sample["error"]
    assert json.dumps(options) == before
    return sent[0]


@pytest.mark.parametrize("shape", [None, "openai_responses", "anthropic"])
@pytest.mark.parametrize(
    "provider_options",
    [
        {},
        {"service_tier": None},
        {"speed": "standard"},
        {"provider": {"only": ["vendor/fp8"]}},
    ],
)
def test_openrouter_request_without_a_tier_sends_default(
    monkeypatch, shape, provider_options
):
    body = _sent_body(monkeypatch, shape, provider_options)

    assert body["service_tier"] == "default"


def test_openrouter_floor_suffix_sends_default(monkeypatch):
    body = _sent_body(monkeypatch, model="vendor/model:floor")

    assert body["service_tier"] == "default"


@pytest.mark.parametrize(
    "provider_options,model",
    [
        ({"service_tier": "flex"}, {}),
        ({"service_tier": "auto"}, {}),
        ({"serviceTier": "priority"}, {}),
        ({"speed": "fast"}, {}),
        ({"provider": {"order": ["vendor/fast"]}}, {}),
        ({}, {"model": "vendor/model:nitro"}),
        ({}, {"provider": "openai_compatible", "base_url": "https://a.example/v1"}),
    ],
)
def test_default_tier_is_not_added(monkeypatch, provider_options, model):
    body = _sent_body(monkeypatch, None, provider_options, **model)

    assert body.get("service_tier") == provider_options.get("service_tier")


@pytest.mark.parametrize(
    "provider_options",
    [
        {},
        {"service_tier": "default"},
        {"service_tier": "auto"},
        {"speed": "auto"},
        {"serviceTier": "standard"},
        {"provider": {"only": ["vendor"]}},
    ],
)
def test_known_openrouter_cost_always_sends_default(monkeypatch, provider_options):
    model = {"provider": "openrouter", "model": "vendor/model"}
    known = not unpriced_tier_settings(model, {"provider_options": provider_options})

    body = _sent_body(monkeypatch, None, provider_options)

    assert not known or body["service_tier"] == "default"


_PRESET_REFUSAL = "names an OpenRouter preset, which can set another model"


@pytest.mark.parametrize(
    "model_id",
    ["vendor/model@preset/x", "@preset/x", "vendor/model@PreSet/x", "@preset/x:nitro"],
)
@pytest.mark.parametrize(
    "route",
    [
        {"provider": "openrouter"},
        {"provider": "openrouter", "adapter": "openai_responses"},
        {
            "provider": "openai_compatible",
            "base_url": "https://eu.openrouter.ai/api/v1",
        },
    ],
)
@pytest.mark.parametrize("surface", ["wire", "budget", "doctor"])
def test_openrouter_preset_model_id_is_refused(monkeypatch, model_id, route, surface):
    from llm_preflight.doctor import doctor_report
    from llm_preflight.plan import check_budget

    model = {**route, "model": model_id}
    request = {"max_output_tokens": 16}
    config = {"prompt": "ok", "models": [model], "request": request}
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    message = (
        f"model ID {model_id!r} {_PRESET_REFUSAL} or a system prompt; "
        "use the ID without @preset/ and put the settings in the config"
    )

    if surface == "doctor":
        report = doctor_report(config)
        assert report["ok"] is False
        assert any(message in check["message"] for check in report["checks"])
        return
    with pytest.raises(ValueError, match=re.escape(message)):
        if surface == "budget":
            check_budget(config)
        else:
            create_client(model, 10).body("ok", request)


@pytest.mark.parametrize("extra", [["--dry-run"], []])
def test_preset_model_id_stops_the_run_before_any_request(
    tmp_path, monkeypatch, capsys, extra
):
    from llm_preflight.cli import main

    models = [
        {"provider": "openai", "model": "gpt-4.1"},
        {"provider": "openrouter", "model": "vendor/model@preset/x"},
    ]
    config = tmp_path / "bench.json"
    config.write_text(json.dumps({"prompt": "ok", "models": models}))
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    sent = []
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda *args, **kwargs: sent.append(args)
    )
    monkeypatch.setattr(
        "llm_preflight.client.open_public_url",
        lambda *args, **kwargs: sent.append(args),
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv", ["llm-preflight", str(config), "--no-env-file", *extra]
    )

    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 2
    assert _PRESET_REFUSAL in capsys.readouterr().err
    assert sent == []


@pytest.mark.parametrize(
    "model",
    [
        {"provider": "openrouter", "model": "vendor/model"},
        {"provider": "openrouter", "model": "claude-3-haiku@20240307"},
        {"provider": "openrouter", "model": "vendor/preset/model"},
        {
            "provider": "openai_compatible",
            "base_url": "https://a.example/v1",
            "model": "@preset/x",
        },
    ],
)
def test_other_model_ids_and_routes_keep_their_price(model):
    validate_native_request_options(model, {"max_output_tokens": 16})
    assert unpriced_tier_settings(model, {}) == []


def _qwen_reply(monkeypatch, usage, adapter="openai_chat", options=None, **model):
    """One `qwen3.8-max` sample whose reply reports `usage`, and its client."""
    if adapter == "openai_chat":
        choice = {"delta": {"content": "ok"}, "finish_reason": "stop"}
        event = {"choices": [choice], "usage": usage}
        body = f"data: {json.dumps(event)}\n\n".encode()
    else:
        reply = {"status": "completed", "output_text": "ok", "usage": usage}
        body = json.dumps(reply).encode()
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    monkeypatch.setattr(
        "llm_preflight.client.open_public_url",
        lambda *_a, **_k: io.BytesIO(body),
    )
    route = {"provider": "qwen", "model": "qwen3.8-max"}
    if adapter == "openai_responses":
        route["adapter"] = adapter
    client = create_client({**route, **model}, 10)
    sample = client.run("hi", {"retry": {"max_attempts": 1}, **(options or {})})
    assert sample["ok"] is True, sample["error"]
    return client, sample


def _qwen_cost(client, sample):
    from llm_preflight.pricing import apply_public_pricing, estimate_sample_cost

    return estimate_sample_cost(sample, apply_public_pricing(client.model))


def _qwen_usage(adapter, details=None, **extra):
    if adapter == "openai_chat":
        counts = {"prompt_tokens": 3000, "completion_tokens": 20}
        key = "prompt_tokens_details"
    else:
        counts = {"input_tokens": 3000, "output_tokens": 20}
        key = "input_tokens_details"
    return {**counts, **({key: details} if details is not None else {}), **extra}


_MARK = {"cache_control": {"type": "ephemeral"}}
# The caller's own function: any other entry is a tool the provider runs.
_MARKED_TOOL = {"type": "function", "function": {"name": "f"}, **_MARK}
_SESSION_HEADER = {"headers": {"x-dashscope-session-cache": "enable"}}
_MARKED_PROMPT = [{"type": "text", "text": "s", **_MARK}]
_BREAKPOINT_PROMPT = [
    {"type": "text", "text": "s", "prompt_cache_breakpoint": {"mode": "explicit"}}
]


@pytest.mark.parametrize("details", [None, {"cache_write_tokens": None}])
@pytest.mark.parametrize(
    ("adapter", "options", "model"),
    [
        ("openai_chat", {"provider_options": {"extra": _MARK}}, {}),
        ("openai_chat", {"system_prompt": _MARKED_PROMPT}, {}),
        ("openai_chat", {"system_prompt": _BREAKPOINT_PROMPT}, {}),
        (
            "openai_chat",
            {"provider_options": {"prompt_cache_options": {"mode": "implicit"}}},
            {},
        ),
        ("openai_responses", {"provider_options": {"prompt_cache_options": {}}}, {}),
        ("openai_responses", {}, _SESSION_HEADER),
    ],
)
def test_qwen_reply_without_a_write_count_has_no_cost_when_a_write_was_asked(
    monkeypatch, adapter, options, model, details
):
    client, sample = _qwen_reply(
        monkeypatch, _qwen_usage(adapter, details), adapter, options, **model
    )

    assert sample["unreported_cache_write"] is True
    assert _qwen_cost(client, sample) is None


@pytest.mark.parametrize(
    ("adapter", "options", "model"),
    [
        ("openai_chat", {}, {}),
        ("openai_chat", {"provider_options": {"tools": [_MARKED_TOOL]}}, {}),
        (
            "openai_chat",
            {"provider_options": {"prompt_cache_options": {"mode": "explicit"}}},
            {},
        ),
        ("openai_chat", {}, _SESSION_HEADER),
        ("openai_responses", {}, {}),
    ],
)
def test_qwen_reply_without_a_write_count_keeps_its_cost_when_none_was_asked(
    monkeypatch, adapter, options, model
):
    client, sample = _qwen_reply(
        monkeypatch, _qwen_usage(adapter), adapter, options, **model
    )

    assert "unreported_cache_write" not in sample
    assert _qwen_cost(client, sample) == pytest.approx(0.00612)


@pytest.mark.parametrize(("written", "cost"), [(0, 0.00612), (2156, None)])
def test_qwen_stated_write_count_is_priced_as_before(monkeypatch, written, cost):
    usage = _qwen_usage("openai_chat", {"cache_creation_input_tokens": written})
    options = {"provider_options": {"extra": _MARK}}

    client, sample = _qwen_reply(monkeypatch, usage, "openai_chat", options)

    assert "unreported_cache_write" not in sample
    assert sample["cache_write_input_tokens"] == written
    assert _qwen_cost(client, sample) == (cost and pytest.approx(cost))


_OWN_RATES = {
    "input_cost_per_million": 2.0,
    "output_cost_per_million": 6.0,
    "cache_write_input_cost_per_million": 2.5,
}


def _billing_detail(**details):
    return {"x_details": [{"prompt_tokens_details": details}]}


@pytest.mark.parametrize(
    ("written", "rates", "cost"),
    [(2156, _OWN_RATES, 0.007198), (2156, {}, None), (0, {}, 0.00612)],
)
def test_session_cache_writes_are_read_from_x_details(
    monkeypatch, written, rates, cost
):
    usage = _qwen_usage(
        "openai_responses", **_billing_detail(cache_creation_input_tokens=written)
    )

    client, sample = _qwen_reply(
        monkeypatch, usage, "openai_responses", **_SESSION_HEADER, **rates
    )

    assert sample["cache_write_input_tokens"] == written
    assert _qwen_cost(client, sample) == (cost and pytest.approx(cost))


@pytest.mark.parametrize(
    "details", [{"cache_write_tokens": 2156}, {"cache_write_tokens": None}]
)
def test_writes_in_both_responses_fields_are_counted_once(monkeypatch, details):
    usage = _qwen_usage(
        "openai_responses",
        details,
        **_billing_detail(cache_write_tokens=2156, cache_creation_input_tokens=2156),
    )

    client, sample = _qwen_reply(monkeypatch, usage, "openai_responses", **_OWN_RATES)

    assert sample["cache_write_input_tokens"] == 2156
    assert _qwen_cost(client, sample) == pytest.approx(0.007198)


_ENTRY = {"prompt_tokens_details": {"cache_creation_input_tokens": 1000}}


@pytest.mark.parametrize(
    ("x_details", "written"),
    [
        ("text", None),
        ([None], None),
        ({}, None),
        ([{"prompt_tokens_details": "text"}], None),
        ([_ENTRY, _ENTRY], 2000),
        ([{"prompt_tokens_details": {"cache_write_tokens": "12"}}, _ENTRY], "12"),
    ],
)
def test_malformed_x_details_does_not_fail_the_reply(monkeypatch, x_details, written):
    usage = _qwen_usage("openai_responses", x_details=x_details)

    client, sample = _qwen_reply(
        monkeypatch, usage, "openai_responses", **_SESSION_HEADER, **_OWN_RATES
    )

    assert sample.get("cache_write_input_tokens") == written
    assert (_qwen_cost(client, sample) is None) is (written != 2000)


def _reply(monkeypatch, provider, usage, *, adapter=None, chunks=(), finish="stop"):
    """The sample of one mocked reply; `chunks` are usage objects sent before it."""

    def chat_line(sent, reason):
        event = {
            "choices": [{"delta": {"content": "ok"}, "finish_reason": reason}],
            "usage": sent,
        }
        return f"data: {json.dumps(event)}\n".encode()

    if adapter:
        body = json.dumps(
            {"status": "completed", "output_text": "ok", "usage": usage}
        ).encode()
    else:
        lines = [chat_line(sent, None) for sent in chunks]
        body = b"".join([*lines, chat_line(usage, finish)])
    monkeypatch.setattr(
        "llm_preflight.client.open_public_url",
        lambda request, timeout: io.BytesIO(body),
    )
    monkeypatch.setenv("PREFLIGHT_TEST_KEY", "test")
    model = {
        **PROVIDER_DEFAULTS.get(provider, {}),
        "provider": provider,
        "model": "grok-4.7",
        "api_key_env": "PREFLIGHT_TEST_KEY",  # pragma: allowlist secret
        **({"adapter": adapter} if adapter else {}),
    }
    model.setdefault("base_url", "https://llm.example.test/v1")
    client = create_client(model, 10)
    return client.run("hello", {"retry": {"max_attempts": 1}})


def _xai_usage(adapter, prompt, output, reasoning=None, total=None, cached=0):
    names = (
        ("input_tokens", "output_tokens", "input_tokens_details")
        if adapter
        else ("prompt_tokens", "completion_tokens", "prompt_tokens_details")
    )
    usage = {
        names[0]: prompt,
        names[1]: output,
        names[2]: {"cached_tokens": cached},
    }
    if reasoning is not None:
        usage[names[1] + "_details"] = {"reasoning_tokens": reasoning}
    if total is not None:
        usage["total_tokens"] = total
    return usage


_XAI_ADAPTERS = [None, "openai_responses"]


@pytest.mark.parametrize("adapter", _XAI_ADAPTERS)
@pytest.mark.parametrize(
    "reasoning,total,cached,cost",
    [(110, 151, 0, 0.000778), (110, 151, 8, 0.000766), (94, 135, 6, 0.000673)],
)
def test_xai_reasoning_outside_completion_tokens_is_priced(
    monkeypatch, snapshot_review_day, adapter, reasoning, total, cached, cost
):
    from llm_preflight.pricing import apply_public_pricing, estimate_sample_cost

    usage = _xai_usage(adapter, 32, 9, reasoning, total, cached)

    sample = _reply(monkeypatch, "xai", usage, adapter=adapter)

    assert sample["ok"] is True
    assert sample["output_tokens"] == 9 + reasoning
    priced = apply_public_pricing({"provider": "xai", "model": "grok-4.7"})
    assert estimate_sample_cost(sample, priced) == pytest.approx(cost, abs=5e-7)


@pytest.mark.parametrize("adapter", _XAI_ADAPTERS)
def test_xai_reasoning_already_in_the_output_is_not_added_twice(monkeypatch, adapter):
    usage = _xai_usage(adapter, 1270, 377, 316, 1647)

    sample = _reply(monkeypatch, "xai", usage, adapter=adapter)

    assert sample["output_tokens"] == 377


@pytest.mark.parametrize("adapter", _XAI_ADAPTERS)
@pytest.mark.parametrize(
    "reasoning,total",
    [
        (110, 150),
        (110, None),
        ("110", 151),
        (None, 151),
        (0, 151),
        (110, "151"),
    ],
)
def test_xai_usage_that_does_not_add_up_has_unknown_cost(
    monkeypatch, adapter, reasoning, total
):
    usage = _xai_usage(adapter, 32, 9, reasoning, total)

    sample = _reply(monkeypatch, "xai", usage, adapter=adapter)

    assert sample["ok"] is True
    assert sample["output_tokens"] is None


def test_xai_disagreeing_final_chunk_replaces_an_earlier_count(monkeypatch):
    earlier = _xai_usage(None, 32, 9, total=41)

    sample = _reply(
        monkeypatch, "xai", _xai_usage(None, 32, 9, 110, 999), chunks=[earlier]
    )

    assert sample["output_tokens"] is None


def test_xai_stopped_reply_with_disagreeing_usage_has_no_output_count(monkeypatch):
    usage = _xai_usage(None, 32, 9, 110, 999)

    sample = _reply(monkeypatch, "xai", usage, finish="length")

    assert sample["ok"] is False
    assert sample["output_tokens"] is None


@pytest.mark.parametrize("adapter", _XAI_ADAPTERS)
@pytest.mark.parametrize("reasoning", [None, 0])
def test_xai_usage_without_total_or_reasoning_is_unchanged(
    monkeypatch, adapter, reasoning
):
    usage = _xai_usage(adapter, 32, 9, reasoning)

    sample = _reply(monkeypatch, "xai", usage, adapter=adapter)

    assert sample["output_tokens"] == 9


@pytest.mark.parametrize(
    "provider,adapter",
    [
        ("openai", None),
        ("openai", "openai_responses"),
        ("openrouter", None),
        ("deepseek", None),
        ("qwen", None),
        ("openai_compatible", None),
    ],
)
def test_other_providers_ignore_reasoning_outside_the_output(
    monkeypatch, provider, adapter
):
    usage = _xai_usage(adapter, 32, 9, 110, 151)

    sample = _reply(monkeypatch, provider, usage, adapter=adapter)

    assert sample["output_tokens"] == 9


_RUNTIME_URL = "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1"
_GPT_EXPLICIT = {"provider_options": {"prompt_cache_options": {"mode": "explicit"}}}
_GPT_ROUTES = {
    "openai": ("gpt-6.2-sol", "OPENAI_API_KEY", {}),
    "openrouter": ("openai/gpt-6.2-sol", "OPENROUTER_API_KEY", {}),
    "bedrock": (
        "us.openai.gpt-6.2-sol",
        "AWS_BEARER_TOKEN_BEDROCK",
        {"base_url": _RUNTIME_URL},
    ),
}


def _gpt_sample(monkeypatch, adapter=None, options=None, details=None, **route):
    """The sample of one mocked GPT reply with 2,000 input tokens."""
    provider = route.setdefault("provider", "openai")
    default_model, key_env, extra = _GPT_ROUTES[provider]
    if adapter != "openai_responses":
        usage = {"prompt_tokens": 2000, "completion_tokens": 100}
        if details is not None:
            usage["prompt_tokens_details"] = details
        choice = {"delta": {"content": "ok"}, "finish_reason": "stop"}
        body = f"data: {json.dumps({'choices': [choice], 'usage': usage})}\n\n"
    else:
        usage = {"input_tokens": 2000, "output_tokens": 100}
        if details is not None:
            usage["input_tokens_details"] = details
        reply = {"status": "completed", "output_text": "ok", "usage": usage}
        body = json.dumps(reply)
    monkeypatch.setenv(key_env, "fake-key")
    monkeypatch.setattr(
        "llm_preflight.client.open_public_url",
        lambda *_a, **_k: io.BytesIO(body.encode()),
    )
    model = {"model": default_model, **extra, **route}
    if adapter:
        model["adapter"] = adapter
    client = create_client(model, 10)
    sample = client.run("hi", {"retry": {"max_attempts": 1}, **(options or {})})
    assert sample["ok"], sample["error"]
    return sample


@pytest.mark.parametrize("details", [None, {"cache_write_tokens": None}])
@pytest.mark.parametrize("adapter", ["openai_compatible_chat", "openai_responses"])
def test_gpt_unreported_writes_cost_the_write_rate(monkeypatch, adapter, details):
    from llm_preflight.pricing import apply_public_pricing, estimate_sample_cost

    sample = _gpt_sample(monkeypatch, adapter, details=details)
    model = apply_public_pricing({"provider": "openai", "model": "gpt-6.2-sol"})

    assert sample["possible_cache_write"] is True
    assert estimate_sample_cost(sample, model) == pytest.approx(0.006)


@pytest.mark.parametrize(
    ("route", "options", "can_write"),
    [
        ({}, _GPT_EXPLICIT, False),
        ({}, {**_GPT_EXPLICIT, "system_prompt": _BREAKPOINT_PROMPT}, True),
        ({"model": "gpt-5.5"}, {}, False),
        ({"provider": "openrouter"}, {}, True),
        ({"provider": "openrouter"}, _GPT_EXPLICIT, False),
        ({"provider": "bedrock"}, {}, True),
        ({"provider": "bedrock"}, _GPT_EXPLICIT, False),
        ({"provider": "bedrock", "model": "openai.gpt-5.6-sol"}, _GPT_EXPLICIT, True),
        ({"model": "ft:gpt-6.2-sol:org::abc"}, {}, True),
        ({"model": "ft:gpt-5.6-sol-2026-07-09:org:name:abc"}, {}, True),
        ({"model": "ft:gpt-4.1-2025-04-14:org::abc"}, {}, False),
        ({"model": "ft:gpt-4o-mini-2024-07-18:org::abc"}, {}, False),
        ({"model": "ft:gpt-6.2-sol:org::abc"}, _GPT_EXPLICIT, False),
        (
            {"model": "gpt-daybreak-blue-latest", "adapter": "openai_responses"},
            {},
            True,
        ),
        (
            {"model": "gpt-daybreak-red-latest", "adapter": "openai_responses"},
            {},
            True,
        ),
        ({"model": "gpt-daybreak-blue-6-sol"}, {}, True),
        ({"model": "gpt-daybreak-blue-5.5"}, {}, False),
        (
            {"provider": "openrouter", "model": "openai/gpt-daybreak-blue-6-sol"},
            {},
            True,
        ),
        (
            {
                "provider": "openrouter",
                "model": "openai/gpt-daybreak-blue-latest:floor",
            },
            {},
            True,
        ),
        (
            {
                "provider": "openrouter",
                "model": "openai/gpt-daybreak-red-latest:floor",
            },
            {},
            True,
        ),
        (
            {
                "provider": "openrouter",
                "model": "openai/gpt-daybreak-blue-latest:floor",
            },
            _GPT_EXPLICIT,
            False,
        ),
    ],
)
def test_gpt_sample_says_whether_the_request_could_write(
    monkeypatch, route, options, can_write
):
    sample = _gpt_sample(monkeypatch, options=options, **route)

    assert sample.get("possible_cache_write", False) is can_write


@pytest.mark.parametrize(
    ("provider", "name", "family"),
    [
        ("openai", "gpt-5.5", None),
        ("openai", "gpt-5.6", "openai"),
        ("openrouter", "openai/gpt-5.5", None),
        ("openrouter", "openai/gpt-5.6", "openai"),
        ("bedrock", "openai.gpt-5.5", None),
        ("bedrock", "openai.gpt-5.6", "openai"),
    ],
)
def test_openai_write_surcharge_starts_at_gpt_5_6(provider, name, family):
    assert _dearer_write_family({"provider": provider, "model": name}) == family


# The `~openai/` aliases OpenRouter lists with a write price, read 2026-12-28.
_GPT_ALIASES = [
    f"~openai/gpt-{name}-latest" for name in ("astra", "sol", "terra", "luna")
]


@pytest.mark.parametrize(
    "model",
    [
        *_GPT_ALIASES,
        "~openai/gpt-sol-latest:floor",
        "~openai/gpt-latest",
        "~openai/gpt-latest:floor",
    ],
)
def test_gpt_alias_unreported_writes_cost_the_write_rate(monkeypatch, model):
    from llm_preflight.pricing import estimate_sample_cost

    sample = _gpt_sample(monkeypatch, provider="openrouter", model=model)
    listed = {
        "provider": "openrouter",
        "model": model,
        "input_cost_per_million": 2.0,
        "output_cost_per_million": 10.0,
        "cache_write_input_cost_per_million": 2.5,
        "pricing_metadata": {"source": "openrouter routed", "prompt_sizes": "all"},
    }

    assert sample["possible_cache_write"] is True
    assert estimate_sample_cost(sample, listed) == pytest.approx(0.006)


@pytest.mark.parametrize(
    ("model", "adapter"),
    [
        ("ft:gpt-6.2-sol:org::abc", None),
        ("gpt-daybreak-blue-latest", "openai_responses"),
        ("gpt-daybreak-red-latest", "openai_responses"),
        ("gpt-daybreak-blue-6-sol", None),
    ],
)
def test_fine_tuned_and_daybreak_replies_cost_the_write_rate(
    monkeypatch, model, adapter
):
    from llm_preflight.pricing import estimate_sample_cost

    sample = _gpt_sample(monkeypatch, adapter, model=model)
    owned = {
        "provider": "openai",
        "model": model,
        "input_cost_per_million": 2.0,
        "output_cost_per_million": 10.0,
        "pricing_metadata": {"source": "user override"},
    }
    unrated = {**owned, "pricing_metadata": {"source": "models overlay"}}
    rated = {**unrated, "cache_write_input_cost_per_million": 2.5}
    counted = {**sample, "cache_write_input_tokens": 0}
    short = {**sample, "input_tokens": 1023}

    assert estimate_sample_cost(sample, rated) == pytest.approx(0.006)
    assert estimate_sample_cost(sample, unrated) is None
    assert estimate_sample_cost(counted, rated) == pytest.approx(0.005)
    assert estimate_sample_cost(short, rated) == pytest.approx(0.003046)
    assert estimate_sample_cost(sample, owned) == pytest.approx(0.005)


@pytest.mark.parametrize(
    ("model", "options"),
    [
        ("~openai/gpt-sol-latest", _GPT_EXPLICIT),
        ("~openai/gpt-mini-latest", {}),
        ("openai/gpt-sol-latest", {}),
    ],
    ids=["writes off", "no write price listed", "not an alias"],
)
def test_gpt_alias_rule_names_its_aliases(monkeypatch, model, options):
    sample = _gpt_sample(
        monkeypatch, provider="openrouter", model=model, options=options
    )

    assert "possible_cache_write" not in sample


# The models data loader takes no `~` ID, so the row is labelled by hand.
@pytest.mark.parametrize(
    ("options", "writes"),
    [
        ({}, 1),
        (_GPT_EXPLICIT, 0),
        (
            {
                "provider_options": {
                    **_GPT_EXPLICIT["provider_options"],
                    "cache_control": {"type": "ephemeral", "ttl": "1h"},
                }
            },
            1,
        ),
    ],
    ids=["unasked", "writes off", "cache lifetime"],
)
@pytest.mark.parametrize("model", _GPT_ALIASES)
def test_gpt_alias_overlay_price_without_a_write_rate(model, options, writes):
    from llm_preflight.client import unpriced_cache_write_settings

    row = {
        "provider": "openrouter",
        "model": model,
        "pricing_metadata": {"source": "models overlay"},
    }

    assert len(unpriced_cache_write_settings(row, options)) == writes
