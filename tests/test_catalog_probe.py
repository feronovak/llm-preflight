import json

import pytest

from llm_preflight.catalog_probe import probe_model


def test_probe_records_success_without_saving_response(monkeypatch, tmp_path):
    class Client:
        def accept_length_stop(self):
            pass

        def run(self, *_args, **_kwargs):
            return {"ok": True, "failure_category": None, "response": "OK"}

    monkeypatch.setattr(
        "llm_preflight.catalog_probe.create_client", lambda *_: Client()
    )

    probe = probe_model(
        {
            "provider": "openai",
            "model": "gpt-test",
            "capabilities": {"adapter": "openai_responses"},
        },
        tmp_path / "capabilities.json",
    )

    assert probe["outcome"] == "text-ready"
    assert "response" not in probe


def test_probe_keeps_credential_failures_indeterminate(monkeypatch, tmp_path):
    class Client:
        def accept_length_stop(self):
            pass

        def run(self, *_args, **_kwargs):
            return {
                "ok": False,
                "failure_category": "credentials",
                "error": "HTTP 401",
            }

    monkeypatch.setattr(
        "llm_preflight.catalog_probe.create_client", lambda *_: Client()
    )

    probe = probe_model(
        {"provider": "openai", "model": "gpt-test"},
        tmp_path / "capabilities.json",
    )

    assert probe["outcome"] == "indeterminate"
    assert probe["error_category"] == "credentials"


def test_probe_uses_failure_category_not_error_text_for_transient_failures(
    monkeypatch, tmp_path
):
    class Client:
        def accept_length_stop(self):
            pass

        def run(self, *_args, **_kwargs):
            return {
                "ok": False,
                "failure_category": "timeout",
                "error": "endpoint parameter timed out",
            }

    monkeypatch.setattr(
        "llm_preflight.catalog_probe.create_client", lambda *_: Client()
    )

    probe = probe_model(
        {"provider": "openai", "model": "gpt-test"},
        tmp_path / "capabilities.json",
    )

    assert probe["outcome"] == "indeterminate"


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
        return iter(f"data: {json.dumps(event)}\n".encode() for event in self.events)


def _anthropic_reply(reason):
    return [
        {"type": "content_block_delta", "delta": {"text": "OK"}},
        {"type": "message_delta", "delta": {"stop_reason": reason}},
        {"type": "message_stop"},
    ]


def _chat_reply(reason):
    return [{"choices": [{"delta": {"content": "OK"}, "finish_reason": reason}]}]


def _gemini_reply(reason):
    return [
        {
            "candidates": [
                {"content": {"parts": [{"text": "OK"}]}, "finishReason": reason}
            ]
        }
    ]


def _probe(monkeypatch, tmp_path, provider, model_id, events):
    for name in (
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "XAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "DASHSCOPE_API_KEY",
    ):
        monkeypatch.setenv(name, "test")
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )
    monkeypatch.setattr(
        "llm_preflight.client.open_public_url", lambda *a, **k: _Stream(events)
    )
    model = {"provider": provider, "model": model_id}
    if provider == "openai_compatible":
        model["base_url"] = "https://example.com/v1"
    return probe_model(model, tmp_path / "capabilities.json")


_ROUTES = [
    ("anthropic", "claude-sonnet-5-5", _anthropic_reply, "max_tokens", "refusal"),
    ("gemini", "gemini-2.5-flash", _gemini_reply, "MAX_TOKENS", "SAFETY"),
    *[
        (provider, model_id, _chat_reply, "length", "content_filter")
        for provider, model_id in (
            ("openai", "gpt-4.1-mini"),
            ("openrouter", "z-ai/glm-5.3"),
            ("xai", "grok-4"),
            ("deepseek", "deepseek-flash"),
            ("qwen", "qwen3.8-max"),
            ("openai_compatible", "m"),
        )
    ],
]


@pytest.mark.parametrize(("provider", "model_id", "reply", "limit", "_"), _ROUTES)
def test_probe_records_a_length_stop_as_text_ready(
    monkeypatch, tmp_path, provider, model_id, reply, limit, _
):
    probe = _probe(monkeypatch, tmp_path, provider, model_id, reply(limit))

    assert probe["outcome"] == "text-ready"
    assert probe["request_options"] == {"max_output_tokens": 32}


@pytest.mark.parametrize(("provider", "model_id", "reply", "_", "other"), _ROUTES)
def test_probe_keeps_other_stop_reasons_indeterminate(
    monkeypatch, tmp_path, provider, model_id, reply, _, other
):
    probe = _probe(monkeypatch, tmp_path, provider, model_id, reply(other))

    assert probe["outcome"] == "indeterminate"


@pytest.mark.parametrize("model_id", ["claude-fable-5-2", "claude-mythos-5-1"])
def test_probe_still_fails_a_length_stop_that_failed_before(
    monkeypatch, tmp_path, model_id
):
    events = _anthropic_reply("max_tokens")
    probe = _probe(monkeypatch, tmp_path, "anthropic", model_id, events)

    assert probe["outcome"] == "indeterminate"


@pytest.mark.parametrize(
    "damaged",
    [
        "",
        "{",
        '{"schema_version": 2, "probes": {}}',
        '{"schema_version": 1, "probes": []}',
    ],
)
def test_probe_sends_no_request_with_a_damaged_ledger(monkeypatch, tmp_path, damaged):
    sent = []

    class Client:
        def accept_length_stop(self):
            pass

        def run(self, *_args, **_kwargs):
            sent.append(1)
            return {"ok": True, "failure_category": None}

    monkeypatch.setattr(
        "llm_preflight.catalog_probe.create_client", lambda *_: Client()
    )
    ledger = tmp_path / "capabilities.json"
    ledger.write_text(damaged)

    with pytest.raises(ValueError):
        probe_model({"provider": "openai", "model": "gpt-test"}, ledger)

    assert sent == []
    assert ledger.read_text() == damaged


@pytest.mark.parametrize(
    ("category", "outcome"),
    [("not_found", "unavailable"), ("unsupported_parameter", "text-special")],
)
def test_probe_writes_what_a_refusal_means_to_the_ledger(
    monkeypatch, tmp_path, category, outcome
):
    class Client:
        def accept_length_stop(self):
            pass

        def run(self, *_args, **_kwargs):
            return {"ok": False, "failure_category": category}

    monkeypatch.setattr(
        "llm_preflight.catalog_probe.create_client", lambda *_: Client()
    )
    path = tmp_path / "capabilities.json"

    probe_model({"provider": "openai", "model": "gpt-test"}, path)

    saved = json.loads(path.read_text())["probes"]["openai:gpt-test"]
    assert (saved["outcome"], saved["error_category"]) == (outcome, category)
