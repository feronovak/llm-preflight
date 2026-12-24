"""`--to MODEL` (MCP `to`): every call of that provider is judged against it."""

import json
import sys
from datetime import date

import pytest

from llm_preflight import cli, mcp
from llm_preflight.source_audit import audit_source

TODAY = date(2026, 12, 23)
# Takes a forced tool choice; the target below refuses it.
OLD = "claude-haiku-4-5-20251001"
NEW = "claude-sonnet-5-6"
MODELS = [
    repr(OLD),
    repr("claude-sonnet-4-5-20250929"),  # retired, with a named replacement
    repr(NEW),
    "settings.MODEL",
]


def _write(tmp_path, models=MODELS):
    calls = "".join(
        f"client.messages.create(model={model}, max_tokens=9, messages=[], "
        "tool_choice={'type': 'any'})\n"
        for model in models
    )
    (tmp_path / "app.py").write_text("import anthropic\n" + calls)


def _sites(tmp_path, **options):
    return audit_source(tmp_path, today=TODAY, **options)["call_sites"]


def _run(monkeypatch, *arguments):
    monkeypatch.setattr(cli, "today_utc", lambda: TODAY)
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *map(str, arguments)])
    cli.main()


def _mcp(workspace, arguments):
    params = {"name": "audit_source", "arguments": arguments}
    return mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        workspace,
    )


def test_to_model_judges_every_call_of_the_provider(tmp_path):
    _write(tmp_path)

    sites = _sites(tmp_path, to=NEW)

    assert [site["target_model"] for site in sites] == [NEW] * 4
    assert [site["result"] for site in sites] == [
        "still_breaks",
        "still_breaks",
        "still_breaks",
        "needs_review",
    ]
    assert [f["effect"] for f in sites[3]["findings"]] == ["may_break"]
    assert {site["target_reason"] for site in sites} == {"model chosen as the target"}


def test_to_model_replaces_the_named_replacement(tmp_path):
    _write(tmp_path)

    sites = _sites(tmp_path, to=OLD)

    assert [site["result"] for site in sites] == [
        "ok",
        "swap_only",
        "swap_only",
        "needs_review",
    ]
    assert all(site["findings"] == [] for site in sites)


def test_without_to_each_call_keeps_its_own_target(tmp_path):
    _write(tmp_path)

    assert [site["target_model"] for site in _sites(tmp_path)] == [
        OLD,
        NEW,
        NEW,
        None,
    ]


@pytest.mark.parametrize(
    "target",
    [
        "claude-unheard-of",
        "gpt-5.5",
        f"openai/{NEW}",
        f"sk-secret/anthropic/{NEW}",
        f"anthropic:{NEW}",
    ],
)
def test_to_refuses_a_model_without_a_behaviour_row(tmp_path, target):
    _write(tmp_path)

    with pytest.raises(ValueError, match="no behaviour row") as raised:
        _sites(tmp_path, to=target)

    assert NEW in str(raised.value)  # says what can be chosen
    assert "sk-secret" not in str(raised.value)


@pytest.mark.parametrize("target", [f"anthropic/{NEW}", "claude-haiku-4-5"])
def test_to_takes_a_prefixed_id_or_an_alias(tmp_path, target):
    _write(tmp_path)

    assert {site["target_model"] for site in _sites(tmp_path, to=target)} == {target}


def test_cli_to_judges_against_the_model(tmp_path, monkeypatch, capsys):
    _write(tmp_path, [repr(OLD)])

    with pytest.raises(SystemExit) as exit_code:
        _run(
            monkeypatch,
            "--audit-source",
            tmp_path,
            "--to",
            NEW,
            "--ci",
            "--fail-on-call-sites",
        )

    assert exit_code.value.code == 1
    assert f"Judged against {NEW} (model chosen as the target)" in (
        capsys.readouterr().out
    )


@pytest.mark.parametrize(
    "arguments, message",
    [
        (["--audit-source", ".", "--to", "claude-unheard-of"], "no behaviour row"),
        (["--audit-source", ".", "--to", ""], "no behaviour row"),
        (["--to", NEW], "--to requires --audit-source"),
    ],
)
def test_cli_to_usage_errors_exit_2(tmp_path, monkeypatch, capsys, arguments, message):
    _write(tmp_path)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit) as exit_code:
        _run(monkeypatch, *arguments)

    assert exit_code.value.code == 2
    assert message in capsys.readouterr().err


def test_mcp_to_judges_every_call_of_the_provider(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp, "today_utc", lambda: TODAY)
    _write(tmp_path)

    content = _mcp(tmp_path, {"to": NEW})["result"]["structuredContent"]

    assert content["call_sites"] == _sites(tmp_path, to=NEW)


def test_mcp_to_without_a_behaviour_row_is_a_tool_error(tmp_path):
    result = _mcp(tmp_path, {"to": "claude-unheard-of"})["result"]

    assert result["isError"] is True
    assert "no behaviour row" in json.dumps(result)


@pytest.mark.parametrize("value", ["", 5, None])
def test_mcp_to_must_be_a_non_empty_string(tmp_path, value):
    assert _mcp(tmp_path, {"to": value})["error"]["code"] == -32602
