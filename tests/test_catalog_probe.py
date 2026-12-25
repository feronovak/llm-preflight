import json

import pytest

from llm_preflight import cli, decision, runner
from llm_preflight.catalog_probe import probe_models
from llm_preflight.commands import common


def probe_model(model, ledger_path):
    """Probe one model and return what the ledger was given."""
    found = []
    probe_models([model], ledger_path, ledger_path.parent / "results", {}, found.append)
    return found[0]


def test_probe_records_success_without_saving_response(monkeypatch, tmp_path):
    class Client:
        model = {"base_url": None}  # noqa: RUF012

        def accept_length_stop(self):
            pass

        def run(self, *_args, **_kwargs):
            return {"ok": True, "failure_category": None, "response": "OK"}

    monkeypatch.setattr("llm_preflight.runner.create_client", lambda *_: Client())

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
        model = {"base_url": None}  # noqa: RUF012

        def accept_length_stop(self):
            pass

        def run(self, *_args, **_kwargs):
            return {
                "ok": False,
                "failure_category": "credentials",
                "error": "HTTP 401",
            }

    monkeypatch.setattr("llm_preflight.runner.create_client", lambda *_: Client())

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
        model = {"base_url": None}  # noqa: RUF012

        def accept_length_stop(self):
            pass

        def run(self, *_args, **_kwargs):
            return {
                "ok": False,
                "failure_category": "timeout",
                "error": "endpoint parameter timed out",
            }

    monkeypatch.setattr("llm_preflight.runner.create_client", lambda *_: Client())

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
        model = {"base_url": None}  # noqa: RUF012

        def accept_length_stop(self):
            pass

        def run(self, *_args, **_kwargs):
            sent.append(1)
            return {"ok": True, "failure_category": None}

    monkeypatch.setattr("llm_preflight.runner.create_client", lambda *_: Client())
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
        model = {"base_url": None}  # noqa: RUF012

        def accept_length_stop(self):
            pass

        def run(self, *_args, **_kwargs):
            return {"ok": False, "failure_category": category}

    monkeypatch.setattr("llm_preflight.runner.create_client", lambda *_: Client())
    path = tmp_path / "capabilities.json"

    probe_model({"provider": "openai", "model": "gpt-test"}, path)

    saved = json.loads(path.read_text())["probes"]["openai:gpt-test"]
    assert (saved["outcome"], saved["error_category"]) == (outcome, category)


CANDIDATE = {
    "provider": "openai_compatible",
    "base_url": "https://example.com/v1",
    "catalog_type": "text-candidate",
    "input_cost_per_million": 1,
    "output_cost_per_million": 1,
}


def _probe_command(monkeypatch, tmp_path, *flags, models=None, reply=None, **limits):
    """`catalog probe` of two candidates; returns the exit code and requests."""
    models = models or [{**CANDIDATE, "model": name} for name in ("one", "two")]
    config = tmp_path / "watch.json"
    config.write_text(json.dumps({"prompt": "ok", "models": models, **limits}))
    sent = []

    class Client:
        model = {"base_url": "https://example.com/v1"}  # noqa: RUF012

        def accept_length_stop(self):
            pass

        def run(self, *_args, **_kwargs):
            sent.append(1)
            return {
                "ok": True,
                "failure_category": None,
                "latency_seconds": 0.1,
                "input_tokens": 1,
                "output_tokens": 1,
                "response": "OK",
                "error": None,
                **(reply or {}),
            }

    if all(model.get("base_url") for model in models):
        monkeypatch.setattr(runner, "create_client", lambda *_: Client())
    monkeypatch.setattr(common, "interactive_input", lambda *_: "y")
    argv = ["llm-preflight", "catalog", "probe", str(config)]
    argv += ["--models", "all", "--no-env-file", *flags]
    monkeypatch.setattr("sys.argv", argv)
    try:
        cli.main()
    except SystemExit as ended:
        return ended.code, sent
    return 0, sent


@pytest.mark.parametrize(
    ("limits", "reason"),
    [
        ({"max_requests": 1}, "exceed max_requests"),
        ({"max_estimated_cost_usd": 0.0000001}, "exceeds max_estimated_cost_usd"),
        ({"require_current_pricing": True}, "pricing coverage is incomplete"),
    ],
)
def test_probe_obeys_limits(monkeypatch, tmp_path, capsys, limits, reason):
    code, sent = _probe_command(monkeypatch, tmp_path, **limits)

    assert code == 2 and sent == []
    assert reason in capsys.readouterr().err
    assert not (tmp_path / ".llm-preflight" / "capabilities.json").exists()


def test_probe_saves_its_result_and_ledger(monkeypatch, tmp_path, capsys):
    code, sent = _probe_command(monkeypatch, tmp_path, max_requests=2)

    assert code == 0 and len(sent) == 2
    assert "openai_compatible:two → text-ready" in capsys.readouterr().out
    assert len(list((tmp_path / "results").glob("*.json"))) == 1
    ledger = json.loads((tmp_path / ".llm-preflight" / "capabilities.json").read_text())
    assert len(ledger["probes"]) == 2


def test_failed_save_prints_result(monkeypatch, tmp_path, capsys):
    def refuse(result, output_dir):
        raise OSError("disk full")

    monkeypatch.setattr(runner, "save_result", refuse)

    code, sent = _probe_command(monkeypatch, tmp_path)

    assert code == 2 and len(sent) == 2
    out, err = capsys.readouterr()
    assert '"samples"' in out and "disk full" in err


def test_unwritable_ledger_sends_no_request(monkeypatch, tmp_path, capsys):
    folder = tmp_path / "frozen"
    folder.mkdir(mode=0o500)

    code, sent = _probe_command(
        monkeypatch, tmp_path, "--ledger", str(folder / "caps.json")
    )

    assert code == 2 and sent == []
    assert "caps.json" in capsys.readouterr().err


def test_failed_ledger_write_keeps_every_reply(monkeypatch, tmp_path, capsys):
    def refuse(path, probe):
        raise OSError("disk full")

    monkeypatch.setattr("llm_preflight.catalog_probe.record_probe", refuse)

    code, sent = _probe_command(monkeypatch, tmp_path)

    assert code == 2 and len(sent) == 2
    out, err = capsys.readouterr()
    assert "openai_compatible:two → text-ready" in out
    (saved,) = (tmp_path / "results").glob("*.json")
    assert "disk full" in err and str(saved) in err
    models = json.loads(saved.read_text())["models"]
    assert [len(model["samples"]) for model in models] == [1, 1]


def test_a_model_the_client_refuses_exits_2_and_keeps_finished_replies(
    monkeypatch, tmp_path, capsys
):
    refused = {"provider": "openai_compatible", "model": "no-route"}
    refused["catalog_type"] = "text-candidate"
    models = [{**CANDIDATE, "model": "one"}, refused]
    sent = []
    real = runner.create_client

    class Client:
        model = {"base_url": "https://example.com/v1"}  # noqa: RUF012

        def accept_length_stop(self):
            pass

        def run(self, *_args, **_kwargs):
            sent.append(1)
            return {"ok": True, "failure_category": None}

    monkeypatch.setattr(
        runner,
        "create_client",
        lambda model, timeout: (
            Client() if model.get("base_url") else real(model, timeout)
        ),
    )

    code, _ = _probe_command(monkeypatch, tmp_path, models=models)

    assert code == 2 and len(sent) == 1
    err = capsys.readouterr().err
    assert "requires base_url" in err
    (partial,) = (tmp_path / "results").glob("*.partial.jsonl")
    assert len(partial.read_text().splitlines()) == 1 and str(partial) in err
    ledger = json.loads((tmp_path / ".llm-preflight" / "capabilities.json").read_text())
    assert list(ledger["probes"]) == ["openai_compatible:one"]


@pytest.mark.parametrize("ok", [True, False], ids=["answered", "failed"])
def test_a_probe_result_cannot_approve_a_model(monkeypatch, tmp_path, capsys, ok):
    failure = None if ok else "not_found"
    reply = {"ok": ok, "failure_category": failure, "error": failure}
    code, _ = _probe_command(monkeypatch, tmp_path, reply=reply)
    assert code == 0
    (saved,) = (tmp_path / "results").glob("*.json")

    result = json.loads(saved.read_text())

    assert result["capability_probe"] is True
    assert result["decision"]["state"] == "inconclusive"
    assert "capability probe" in result["decision"]["blocking_warnings"][0]
    assert decision.build_decision(result) == result["decision"]
    approve = ["llm-preflight", "models", "approve", "openai_compatible:one"]
    approve += ["--from", str(saved), "--approved", str(tmp_path / "approved.json")]
    monkeypatch.setattr("sys.argv", approve)
    capsys.readouterr()
    with pytest.raises(SystemExit) as ended:
        cli.main()
    assert ended.value.code == 2
    assert "decision state inconclusive" in capsys.readouterr().err
    assert not (tmp_path / "approved.json").exists()
