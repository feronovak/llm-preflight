import io
import json

import pytest

from llm_preflight.client import create_client
from llm_preflight.providers import PROVIDER_DEFAULTS
from llm_preflight.request_options import dearer_write_family

pytestmark = pytest.mark.usefixtures("public_provider_dns")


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
        "llm_preflight.transport.open_public_url",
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
        "llm_preflight.transport.open_public_url",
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
        "llm_preflight.transport.open_public_url",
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
    assert dearer_write_family({"provider": provider, "model": name}) == family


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
