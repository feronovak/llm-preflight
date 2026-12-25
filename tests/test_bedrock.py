"""Amazon Bedrock on the bedrock-runtime Chat Completions route, mocked transports."""

import io
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from llm_preflight import cli, mcp
from llm_preflight.client import (
    NativeTextClient,
    create_client,
    validate_native_request_options,
)
from llm_preflight.commands import common
from llm_preflight.doctor import doctor_report

BASE_URL = "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1"
MODEL = {
    "provider": "bedrock",
    "model": "global.amazon.ergo-1.0",
    "base_url": BASE_URL,
}


@pytest.fixture(autouse=True)
def _public_host_and_key(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )
    monkeypatch.setattr(
        "llm_preflight.client.open_public_url",
        lambda request, timeout: urllib.request.urlopen(request, timeout),
    )
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bedrock-test-key")


class _Stream:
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
            [f"data: {json.dumps(e)}\n".encode() for e in self.events]
            + [b"data: [DONE]\n"]
        )


def _chunk(delta=None, finish=None, **extra):
    return {
        "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}],
        **extra,
    }


def _run(monkeypatch, events, model=None, options=None, calls=None):
    def fake(request, timeout):
        if calls is not None:
            calls.append(request)
        return _Stream(events)

    monkeypatch.setattr("urllib.request.urlopen", fake)
    return create_client(model or MODEL, 10).run(
        "hello",
        {"max_output_tokens": 8, "retry": {"max_attempts": 1}, **(options or {})},
    )


GOOD = [_chunk({"content": "ok"}), _chunk({}, "stop")]


def test_bedrock_requires_base_url():
    with pytest.raises(ValueError, match="requires base_url"):
        create_client({"provider": "bedrock", "model": "global.amazon.ergo-1.0"}, 10)


@pytest.mark.parametrize(
    "url",
    [
        "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1",
        "https://bedrock-runtime.eu-west-1.amazonaws.com/openai/v1",
        "https://bedrock-runtime.us-gov-west-1.amazonaws.com/openai/v1",
        "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/",
    ],
)
def test_bedrock_accepts_regional_runtime_routes(url):
    client = create_client({**MODEL, "base_url": url}, 10)
    assert isinstance(client, NativeTextClient)


@pytest.mark.parametrize(
    "url",
    [
        "http://bedrock-runtime.us-east-1.amazonaws.com/openai/v1",
        "https://bedrock-runtime.us-east-1.amazonaws.com:8443/openai/v1",
        "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1?x=1",
        "https://user@bedrock-runtime.us-east-1.amazonaws.com/openai/v1",
        "https://bedrock-runtime.cn-north-1.amazonaws.com.cn/openai/v1",
        "https://bedrock-runtime-fips.us-east-1.amazonaws.com/openai/v1",
        "https://bedrock-mantle.us-east-1.api.aws/v1",
        "https://bedrock-runtime.us-east-1.amazonaws.com/v1",
        "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/chat/completions",
        "https://bedrock-runtime.us-east-1.amazonaws.com.evil.test/openai/v1",
        "https://evilbedrock-runtime.us-east-1.amazonaws.com/openai/v1",
    ],
)
def test_bedrock_refuses_other_routes(url):
    with pytest.raises(ValueError, match="bedrock-runtime|credentials"):
        create_client({**MODEL, "base_url": url}, 10)


def test_bedrock_refuses_model_arn():
    arn = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/global.amazon.ergo-1.0"
    with pytest.raises(ValueError, match="inference-profile ID"):
        create_client({**MODEL, "model": arn}, 10)


def test_bedrock_posts_chat_completions_with_bearer_key(monkeypatch):
    calls = []
    sample = _run(monkeypatch, GOOD, calls=calls)
    assert sample["ok"] is True and sample["response"] == "ok"
    assert calls[0].full_url == BASE_URL + "/chat/completions"
    assert calls[0].get_header("Authorization") == "Bearer bedrock-test-key"
    assert json.loads(calls[0].data)["model"] == "global.amazon.ergo-1.0"


def test_bedrock_refuses_responses_adapter():
    with pytest.raises(ValueError, match="adapter=openai_compatible_chat"):
        create_client({**MODEL, "adapter": "openai_responses"}, 10)


def test_bedrock_refuses_input_images(monkeypatch):
    sample = _run(
        monkeypatch,
        GOOD,
        options={
            "input_images": [{"mime_type": "image/png", "data": "AAAA", "name": "a"}]
        },
    )
    assert sample["ok"] is False and "text only" in sample["error"]


@pytest.mark.parametrize("option", ["tools", "documents", "connectors", "web_search"])
def test_bedrock_refuses_tools_and_hosted_retrieval(option):
    with pytest.raises(ValueError, match="does not execute tools"):
        validate_native_request_options(
            MODEL, {"provider_options": {"bedrock": {option: []}}}
        )


def test_bedrock_refuses_non_standard_service_tier():
    with pytest.raises(ValueError, match="standard pricing"):
        validate_native_request_options(
            MODEL, {"provider_options": {"bedrock": {"service_tier": "priority"}}}
        )


@pytest.mark.parametrize(
    "key", ["model", "messages", "stream", "max_tokens", "max_completion_tokens"]
)
def test_bedrock_provider_options_cannot_override_model_or_limits(key):
    with pytest.raises(ValueError, match="cannot override"):
        validate_native_request_options(
            MODEL, {"provider_options": {"bedrock": {key: 1}}}
        )


def test_bedrock_max_tokens_parameter_default_and_explicit(monkeypatch):
    calls = []
    _run(monkeypatch, GOOD, calls=calls)
    body = json.loads(calls[0].data)
    assert body["max_completion_tokens"] == 8 and "max_tokens" not in body
    calls.clear()
    _run(
        monkeypatch,
        GOOD,
        model={**MODEL, "max_tokens_parameter": "max_tokens"},
        calls=calls,
    )
    body = json.loads(calls[0].data)
    assert body["max_tokens"] == 8 and "max_completion_tokens" not in body
    with pytest.raises(ValueError, match="max_tokens_parameter"):
        create_client({**MODEL, "max_tokens_parameter": "max_output_tokens"}, 10)


def test_bedrock_usage_from_final_chunk_with_cached_tokens(monkeypatch):
    usage = {
        "choices": [],
        "model": "amazon.ergo-1.0",
        "usage": {
            "prompt_tokens": 12,
            "completion_tokens": 30,
            "prompt_tokens_details": {"cached_tokens": 4},
        },
    }
    sample = _run(monkeypatch, [*GOOD, usage])
    assert sample["input_tokens"] == 12
    assert sample["output_tokens"] == 30
    assert sample["cached_input_tokens"] == 4


def test_bedrock_stream_fails_on_length(monkeypatch):
    sample = _run(monkeypatch, [_chunk({"content": "o"}, "length")])
    assert sample["ok"] is False and "did not finish" in sample["error"]


@pytest.mark.parametrize(
    ("code", "category"),
    [(401, "credentials"), (403, "credentials"), (404, "not_found")],
)
def test_bedrock_http_401_403_credentials_404_not_found(monkeypatch, code, category):
    def refuse(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, code, "no", {}, io.BytesIO(b'{"error":"x"}')
        )

    monkeypatch.setattr("urllib.request.urlopen", refuse)
    sample = create_client(MODEL, 10).run("hi", {"retry": {"max_attempts": 1}})
    assert sample["ok"] is False and sample["failure_category"] == category


def _config(model=None, **extra):
    return {"prompt": "hi", "models": [model or dict(MODEL)], **extra}


@pytest.mark.parametrize("args", [[], ["--interactive"]])
def test_init_provider_bedrock_refuses_with_example_hint(
    monkeypatch, tmp_path, capsys, args
):
    target = tmp_path / "benchmark.json"
    argv = [
        "llm-preflight",
        "init",
        str(target),
        "--template",
        "provider",
        "--provider",
        "bedrock",
        "--model",
        "global.amazon.ergo-1.0",
        "--api-key-env",
        "AWS_BEARER_TOKEN_BEDROCK",
        *args,
    ]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    with pytest.raises(SystemExit) as caught:
        cli.main()
    assert caught.value.code == 2
    err = capsys.readouterr().err
    assert (
        "https://github.com/feronovak/llm-preflight/blob/main/docs/guides/native-providers.md"
        "#amazon-bedrock"
    ) in err
    assert "examples/" not in err
    guide = Path("docs/guides/native-providers.md").read_text(encoding="utf-8")
    assert "\n## Amazon Bedrock\n" in guide
    assert not target.exists()


def test_catalog_init_refuses_bedrock(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "catalog",
            "init",
            str(tmp_path / "w"),
            "--providers",
            "bedrock",
        ],
    )
    with pytest.raises(SystemExit):
        cli.main()
    assert "unknown providers: bedrock" in capsys.readouterr().err


def test_doctor_reports_missing_bedrock_key(monkeypatch):
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    report = doctor_report(_config())
    assert report["ok"] is False
    assert "AWS_BEARER_TOKEN_BEDROCK" in json.dumps(report["checks"])


def test_doctor_rejects_a_bad_bedrock_route():
    report = doctor_report(_config({**MODEL, "base_url": "https://x.test/models"}))
    assert report["ok"] is False
    assert "bedrock-runtime" in json.dumps(report["checks"])


def test_mcp_contract_pricing_plan_accept_bedrock_config(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(_config(max_requests=1, max_estimated_cost_usd=1))
    )
    for name in ("validate_config", "dry_run_plan"):
        response = mcp._response(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": {"config": "benchmark.json"}},
            },
            tmp_path,
        )
        assert response["result"]["isError"] is False, name
    bad = _config({**MODEL, "model": "arn:aws:bedrock:x"})
    (tmp_path / "bad.json").write_text(json.dumps(bad))
    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "dry_run_plan", "arguments": {"config": "bad.json"}},
        },
        tmp_path,
    )
    assert response["result"]["isError"] is True
    assert "inference-profile" in json.dumps(response)


def test_interactive_run_lists_bedrock_model():
    responses = iter(["all", "", "1", "1", "n"])
    output = []
    common.interactive_selection(
        _config(),
        input_fn=lambda prompt: next(responses),
        output_fn=output.append,
    )
    assert "bedrock" in "\n".join(output)
    assert "global.amazon.ergo-1.0" in "\n".join(output)


def _example(monkeypatch, capsys, flag):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "examples/bedrock-amazon-ergo-1.0.json",
            flag,
            "--json",
            "--no-save",
            "--no-env-file",
        ],
    )
    try:
        cli.main()
        status = 0
    except SystemExit as exc:
        status = exc.code
    return status, json.loads(capsys.readouterr().out)


def test_bedrock_example_passes_offline_checks(monkeypatch, capsys):
    config = json.loads(Path("examples/bedrock-amazon-ergo-1.0.json").read_text())
    assert config["models"][0]["provider"] == "bedrock"
    status, contract = _example(monkeypatch, capsys, "--contract-check")
    assert (status, contract["ok"]) == (0, True)
    status, plan = _example(monkeypatch, capsys, "--dry-run")
    assert status == 0
    assert plan["possible_requests"] == 1
