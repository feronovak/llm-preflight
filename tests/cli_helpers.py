import json
import sys

import pytest

from llm_preflight import cli


def _run_cli(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    cli.main()
    return capsys.readouterr().out


def _capped_config(tmp_path, **extra):
    config = tmp_path / "capped.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "repetitions": 3,
                "warmups": 0,
                "max_requests": 1,
                "models": [{"provider": "mock", "model": "m", "response": "ok"}],
                **extra,
            }
        )
    )
    return config


def _cap_cli(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    captured = capsys.readouterr()
    return exc_info.value.code, captured.out, captured.err


_BENCH = '{"prompt":"Reply with ok.","models":[{"provider":"mock","model":"local"}]}'


def _run_main(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    captured = capsys.readouterr()
    return exc_info.value.code, captured


def _capture_requests(monkeypatch, tmp_path):
    sent = []

    def opener(request, timeout):
        sent.append((request.full_url, request.get_header("Authorization")))
        raise OSError("blocked by test")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "fake-openai-key-for-test")
    monkeypatch.setattr("llm_preflight.transport.open_public_url", opener)
    monkeypatch.setattr("llm_preflight.catalog.open_public_url", opener)
    monkeypatch.setattr(
        "llm_preflight.adapter_base.require_http_url", lambda *a, **k: None
    )
    return sent
