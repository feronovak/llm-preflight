"""Names 3.0.0 removes say what to use instead."""

import json
import sys

import pytest

from llm_preflight import cli

_PREPARE = (
    "llm-preflight catalog prepare WATCH_CONFIG --against APPROVED --output CANDIDATES"
)


def _run(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    try:
        cli.main()
    except SystemExit:
        pass


@pytest.mark.parametrize(
    ("argv", "old", "use"),
    [
        (["watch-new", "missing.json"], "watch-new", "llm-preflight catalog refresh"),
        (
            ["approve-model", "openai:x", "--from", "missing.json"],
            "approve-model",
            "llm-preflight models approve",
        ),
        (["--init", "starter.json"], "--init", "llm-preflight init"),
        (["missing.json", "--fail-fast"], "--fail-fast", "--stop-on any-fail"),
        (["missing.json", "--profiles", "json"], "--profiles", "--tests"),
        (
            ["gate", "missing.json", "--records", ".", "--profiles", "json"],
            "--profiles",
            "--tests",
        ),
    ],
)
def test_old_name_prints_notice(monkeypatch, tmp_path, capsys, argv, old, use):
    monkeypatch.chdir(tmp_path)

    _run(monkeypatch, *argv)

    captured = capsys.readouterr()
    assert f"notice: 3.0.0 removes {old}; use {use}\n" in captured.err
    assert "3.0.0" not in captured.out


@pytest.mark.parametrize("command", [["catalog", "refresh"], ["watch-new"]])
@pytest.mark.parametrize(
    ("flags", "then"),
    [
        (["--test"], "llm-preflight CANDIDATES"),
        (
            ["--interactive"],
            "llm-preflight CANDIDATES --interactive --approve-to APPROVED",
        ),
        (["--smoke"], "llm-preflight CANDIDATES --smoke"),
        (["--tests", "json"], "llm-preflight CANDIDATES --tests LIST"),
        (["--dry-run"], "llm-preflight CANDIDATES --dry-run"),
        (["--no-save"], "llm-preflight CANDIDATES --no-save"),
        (["--output-dir", "results"], "llm-preflight CANDIDATES --output-dir DIR"),
        # A run refuses these together, so the advice must not combine them.
        (
            ["--interactive", "--tests", "json"],
            "llm-preflight CANDIDATES --interactive --approve-to APPROVED",
        ),
        (
            ["--interactive", "--no-save"],
            "llm-preflight CANDIDATES --interactive --no-save",
        ),
    ],
)
def test_removed_name_says_what_to_use(
    monkeypatch, tmp_path, capsys, command, flags, then
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda *_a, **_k: pytest.fail("a removed flag reached discovery"),
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *command, "w.json", *flags])

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 2
    removed = ", ".join(flag for flag in flags if flag.startswith("--"))
    err = capsys.readouterr().err
    assert f"error: 3.0.0 removed {removed} from catalog refresh; " in err
    assert f"use {_PREPARE}, then {then}\n" in err
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "argv",
    [
        ["catalog", "refresh", "missing.json"],
        ["catalog", "prepare", "missing.json", "--against", "a", "--output", "b"],
        ["models", "approve", "openai:x", "--from", "missing.json"],
        ["init", "starter.json"],
        ["missing.json", "--stop-on", "any-fail", "--tests", "json"],
        ["missing.json", "--interactive", "--smoke", "--dry-run"],
    ],
)
def test_kept_name_prints_no_notice(monkeypatch, tmp_path, capsys, argv):
    monkeypatch.chdir(tmp_path)

    _run(monkeypatch, *argv)

    assert "3.0.0" not in capsys.readouterr().err


def test_catalog_prepare_includes_approved_models(
    monkeypatch, tmp_path, august_catalog_review
):
    watch = tmp_path / "watch.json"
    watch.write_text(
        '{"prompt":"hello","max_requests":10,"max_estimated_cost_usd":0.05,'
        '"discovery":[{"provider":"openai"}]}'
    )
    incumbent = {
        "provider": "openai",
        "model": "incumbent",
        "name": "Incumbent",
        "api_key_env": "MY_OPENAI_KEY",  # pragma: allowlist secret
        # A run sends these as written, so masking them would break the run.
        "headers": {"OpenAI-Beta": "assistants=v2"},
    }
    approved = tmp_path / "approved.json"
    approved.write_text(json.dumps({"models": [incumbent]}))
    output = tmp_path / "candidates.json"
    ready = {
        "provider": "openai",
        "model": "ready",
        "catalog_type": "text-ready",
        "capabilities": {"adapter": "openai_responses"},
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
        "pricing_metadata": {"as_of": "2026-08-31"},
    }
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda _value, **_: [ready, {**ready, "model": "incumbent"}],
    )
    monkeypatch.setattr("builtins.input", lambda _prompt: "all")

    _run(
        monkeypatch,
        "catalog",
        "prepare",
        str(watch),
        "--against",
        str(approved),
        "--output",
        str(output),
    )

    assert json.loads(output.read_text())["models"] == [incumbent, ready]
