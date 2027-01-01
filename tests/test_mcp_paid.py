import hashlib
import io
import json
import os
import signal
import sys
import threading
import urllib.error
from datetime import date
from email.message import Message

import pytest
from mcp_helpers import META, _serve, _tool, _tool_call, _validate

from llm_preflight import (
    adapter_base,
    attestation,
    catalog,
    env,
    github_actions,
    mcp,
    mcp_schema,
    redaction,
    runner,
)

# Paid approval on the newer protocol. Mock discovery makes the run count as
# live, so these tests send no request to a provider.
_ELICITING = {**META, "io.modelcontextprotocol/clientCapabilities": {"elicitation": {}}}
_ACCEPT = {"paid_run": {"action": "accept", "content": {"confirm": True}}}


def _paid_config(workspace, **settings):
    config = {
        "prompt": "ok",
        "models": [],
        "discovery": [{"provider": "openai", "limit": 1}],
        **settings,
    }
    (workspace / "benchmark.json").write_text(json.dumps(config))


def _paid_call(workspace, state=None, answers=None, arguments=None):
    params = {
        "_meta": _ELICITING,
        "name": "run_preflight",
        "arguments": {"config": "benchmark.json", **(arguments or {})},
    }
    if state is not None:
        params.update(requestState=state, inputResponses=answers or _ACCEPT)
    return mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        workspace,
    )["result"]


@pytest.fixture
def discovery(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    found = {"provider": "mock", "model": "local", "response": "ok"}
    monkeypatch.setattr(catalog, "discover_models", lambda source, *_: [dict(found)])


@pytest.fixture
def runs(monkeypatch, discovery):
    """Every run that starts, by the models it sends to."""
    started = []
    real = runner.run_benchmark

    def spy(config, **kwargs):
        started.append([m["model"] for m in kwargs["control"].resolved[0]])
        return real(config, **kwargs)

    monkeypatch.setattr(runner, "run_benchmark", spy)
    return started


def test_answered_question_starts_one_run(tmp_path, runs):
    _paid_config(tmp_path)
    question = _paid_call(tmp_path)

    answered = _paid_call(tmp_path, question["requestState"])
    replayed = _paid_call(tmp_path, question["requestState"])

    assert answered["isError"] is False
    assert len(runs) == 1
    assert replayed["resultType"] == "input_required"
    assert replayed["requestState"] != question["requestState"]


def test_approval_is_void_after_config_edit(tmp_path, runs):
    _paid_config(tmp_path)
    question = _paid_call(tmp_path)
    _paid_config(tmp_path, prompt="something else")

    reply = _paid_call(tmp_path, question["requestState"])

    assert reply["resultType"] == "input_required"
    assert runs == []


def test_approval_is_void_after_server_restart(tmp_path, runs):
    _paid_config(tmp_path)
    question = _paid_call(tmp_path)
    mcp._APPROVALS.clear()

    reply = _paid_call(tmp_path, question["requestState"])

    assert reply["resultType"] == "input_required"
    assert runs == []


@pytest.mark.parametrize(
    "answer",
    [
        {"action": "decline"},
        {"action": "cancel"},
        {"action": "accept", "content": {"confirm": False}},
        {"action": "accept", "content": {"confirm": "true"}},
        "yes",
    ],
)
def test_declined_or_expired_answer_sends_nothing(tmp_path, runs, answer):
    _paid_config(tmp_path)
    question = _paid_call(tmp_path)

    declined = _paid_call(tmp_path, question["requestState"], {"paid_run": answer})
    later = _paid_call(tmp_path, question["requestState"])

    assert declined["isError"] is True
    assert "not approved" in declined["structuredContent"]["error"]
    assert later["resultType"] == "input_required"
    assert runs == []


def test_declined_or_expired_answer_sends_nothing_after_the_limit(
    tmp_path, runs, monkeypatch
):
    now = [1000.0]
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    _paid_config(tmp_path)
    question = _paid_call(tmp_path)
    now[0] += 15 * 60 + 1

    reply = _paid_call(tmp_path, question["requestState"])

    assert reply["resultType"] == "input_required"
    assert runs == []


def test_approval_question_names_cost(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "ok",
                "models": [
                    {
                        "provider": "openai_compatible",
                        "model": name,
                        "base_url": "https://llm.example.com/v1",
                        "input_cost_per_million": 1000,
                        "output_cost_per_million": 1000,
                    }
                    for name in ("first-model", "second-model")
                ],
            }
        )
    )
    plan = _tool_call(tmp_path, "dry_run_plan", {"config": "benchmark.json"})
    plan = plan["result"]["structuredContent"]

    message = _paid_call(tmp_path)["inputRequests"]["paid_run"]["params"]["message"]

    assert "openai_compatible/first-model" in message
    assert "openai_compatible/second-model" in message
    assert f"{plan['possible_requests']} requests" in message
    assert f"${plan['maximum_estimated_cost_usd']:.6f}" in message


def test_approval_question_says_when_the_cost_is_unknown(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        '{"prompt":"ok","models":[{"provider":"openai","model":"gpt-test"}]}'
    )

    message = _paid_call(tmp_path)["inputRequests"]["paid_run"]["params"]["message"]

    assert "maximum estimated cost unknown" in message


@pytest.mark.usefixtures("discovery")
def test_env_file_loads_before_discovery_and_the_question(tmp_path, monkeypatch):
    seen = []
    real = catalog.resolve_models

    def resolve(config, **kwargs):
        seen.append(redaction.credential_from_env("TEST_MCP_SECRET"))
        return real(config, **kwargs)

    monkeypatch.setattr(catalog, "resolve_models", resolve)
    monkeypatch.delenv("TEST_MCP_SECRET", raising=False)
    (tmp_path / ".env.production").write_text("TEST_MCP_SECRET=from-file\n")
    _paid_config(tmp_path)

    reply = _paid_call(tmp_path)

    assert reply["resultType"] == "input_required"
    assert seen and seen[0] == "from-file"
    assert "TEST_MCP_SECRET" not in os.environ


def test_paid_result_is_saved(tmp_path, runs):
    _paid_config(tmp_path)

    reply = _paid_call(tmp_path, arguments={"confirm_paid_run": True})

    content = reply["structuredContent"]
    assert content["result_path"].startswith("results/")
    saved = json.loads((tmp_path / content["result_path"]).read_text())
    assert saved["run_id"] == content["run_id"]
    assert not list((tmp_path / "results").glob("*.partial.jsonl"))


def test_mock_run_writes_nothing(tmp_path):
    _paid_config(
        tmp_path,
        discovery=[],
        models=[{"provider": "mock", "model": "local", "response": "ok"}],
    )

    reply = _paid_call(tmp_path)

    assert "result_path" not in reply["structuredContent"]
    assert not (tmp_path / "results").exists()


@pytest.mark.usefixtures("discovery")
@pytest.mark.parametrize("partial_saved", [True, False], ids=["partial", "both-failed"])
def test_paid_result_that_cannot_be_saved_is_returned(
    tmp_path, monkeypatch, partial_saved
):
    def full_disk(result, output_dir):
        raise OSError("disk full")

    if not partial_saved:
        monkeypatch.setattr(runner.PrivateLines, "add", full_disk)
    monkeypatch.setattr(runner, "save_result", full_disk)
    _paid_config(tmp_path)

    reply = _paid_call(tmp_path, arguments={"confirm_paid_run": True})

    content = reply["structuredContent"]
    assert reply["isError"] is True
    assert "disk full" in content["error"]
    if partial_saved:
        assert ".partial.jsonl" in content["error"]
    else:
        assert ".partial.jsonl" not in content["error"]
        assert "kept in" not in content["error"]
    assert content["models"]
    assert str(tmp_path) not in content["error"]
    # A 2026-07-28 client's only text must say the paid result is not lost.
    (block,) = reply["content"]
    assert block["text"] == content["error"]
    assert block["text"].endswith("; the result is in structuredContent")


def test_paid_result_is_never_saved_outside_the_workspace(tmp_path, runs):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "elsewhere").mkdir()
    (workspace / "results").symlink_to(tmp_path / "elsewhere")
    _paid_config(workspace)

    reply = _paid_call(workspace, arguments={"confirm_paid_run": True})

    assert reply["isError"] is True
    assert runs == []
    assert not list((tmp_path / "elsewhere").iterdir())


@pytest.mark.usefixtures("discovery")
def test_stopped_paid_run_ends_the_server_and_names_the_file(
    tmp_path, monkeypatch, capsys
):
    def stopped(config, output_dir):
        raise runner.RunStopped(15, {}, output_dir / "kept.json")

    monkeypatch.setattr(runner, "paid_run", lambda c, d, **_: stopped(c, d))
    _paid_config(tmp_path)
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "run_preflight",
            "arguments": {"config": "benchmark.json", "confirm_paid_run": True},
        },
    }

    with pytest.raises(SystemExit) as exit_info:
        _serve(monkeypatch, capsys, tmp_path, [json.dumps(request)])

    assert exit_info.value.code == 143
    assert "results/kept.json" in capsys.readouterr().err


def test_discover_returns_the_initialize_instructions(tmp_path):
    def ask(method, params):
        request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return mcp._response(request, tmp_path)["result"]

    discovered = ask("server/discover", {"_meta": META})

    assert discovered["instructions"] == ask("initialize", {})["instructions"]


@pytest.mark.parametrize(
    ("name", "arguments", "message"),
    [
        ("audit_source", {"path": ""}, "path must be a non-empty string"),
        ("audit_source", {"all": "yes"}, "all must be a boolean"),
        ("verify", {"record": "r", "max_age_days": 0}, "whole number, 1 to 3650"),
        ("verify", {"record": "r", "max_age_days": True}, "whole number"),
        ("gate", {"records": []}, "records must be a non-empty list"),
        ("gate", {"records": [""]}, "records must be a non-empty list"),
        ("gate", {"records": ["r"], "smoke": 1}, "smoke must be a boolean"),
        ("run_preflight", {"config": 7}, "config must be a non-empty string"),
    ],
)
def test_wrong_argument_value_is_a_tool_error(tmp_path, name, arguments, message):
    response = _tool_call(tmp_path, name, arguments)

    assert response["result"]["isError"] is True
    assert message in response["result"]["structuredContent"]["error"]


@pytest.mark.parametrize(("name", "arguments"), [("no_such_tool", {}), ("verify", [])])
def test_unknown_tool_or_malformed_call_is_a_protocol_error(tmp_path, name, arguments):
    assert _tool_call(tmp_path, name, arguments)["error"]["code"] == -32602


def test_bad_byte_gets_error_reply(tmp_path, monkeypatch, capsys):
    import io

    ping = b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
    stdin = io.TextIOWrapper(io.BytesIO(b'{"id":1,"x":"\xff"}\n' + ping), "utf-8")
    monkeypatch.setattr("sys.stdin", stdin)

    mcp.main(["--workspace", str(tmp_path)])

    bad, good = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert bad["error"]["code"] == -32700
    assert good == {"jsonrpc": "2.0", "id": 2, "result": {}}


@pytest.mark.parametrize(
    "message",
    [{"id": 4}, {"id": 5, "params": {}}, {"id": 6, "method": 7}],
)
def test_message_without_method_is_invalid(tmp_path, message):
    response = mcp._response({"jsonrpc": "2.0", **message}, tmp_path)

    assert response["id"] == message["id"]
    assert response["error"]["code"] == -32600
    assert "method" in response["error"]["message"]


@pytest.mark.usefixtures("discovery")
def test_signal_with_failed_save_ends_the_server(tmp_path, monkeypatch, capsys):
    real = runner.run_benchmark

    def signalled(config, **kwargs):
        result = real(config, **kwargs)
        kwargs["control"].request_stop(signal.SIGTERM)
        return result

    def full_disk(result, output_dir):
        raise OSError("disk full")

    monkeypatch.setattr(runner, "run_benchmark", signalled)
    monkeypatch.setattr(runner, "save_result", full_disk)
    _paid_config(tmp_path)
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "run_preflight",
            "arguments": {"config": "benchmark.json", "confirm_paid_run": True},
        },
    }
    ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
    lines = [json.dumps(call), json.dumps(ping)]

    with pytest.raises(SystemExit) as exit_info:
        _serve(monkeypatch, capsys, tmp_path, lines)

    assert exit_info.value.code == 143
    [reply] = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert reply["id"] == 1
    assert reply["result"]["isError"] is True
    assert reply["result"]["structuredContent"]["models"]


def test_agent_guidance_lets_the_server_ask_the_user(tmp_path):
    request = {"jsonrpc": "2.0", "id": 1, "method": "server/discover"}
    discovered = mcp._response({**request, "params": {"_meta": META}}, tmp_path)

    for text in (
        discovered["result"]["instructions"],
        mcp.SAFE_WORKFLOW,
        mcp_schema.MIGRATE_FOLLOW_UP,
    ):
        flat = " ".join(text.split())
        assert "without `confirm_paid_run`" in flat or (
            "without confirm_paid_run" in flat
        )
        assert "elicitation" in flat


def _served_paid_run(monkeypatch, capsys, workspace, name):
    """A confirmed paid run of a config called `name`, through the server."""
    _paid_config(workspace, name=name)
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "run_preflight",
            "arguments": {"config": "benchmark.json", "confirm_paid_run": True},
        },
    }
    [reply] = _serve(monkeypatch, capsys, workspace, [json.dumps(call)])
    return reply["result"]["structuredContent"]


# Names whose file name reads like a key once the run id follows them.
_KEY_LIKE_NAMES = ["xai-smoke-test", "xai grok check", "summary-sk", "sk support"]


@pytest.mark.usefixtures("discovery")
@pytest.mark.parametrize("name", _KEY_LIKE_NAMES)
def test_reply_names_the_saved_file(tmp_path, monkeypatch, capsys, name):
    content = _served_paid_run(monkeypatch, capsys, tmp_path, name)

    assert (tmp_path / content["result_path"]).is_file()


@pytest.mark.usefixtures("discovery")
@pytest.mark.parametrize("name", _KEY_LIKE_NAMES)
def test_save_error_names_the_partial_file(tmp_path, monkeypatch, capsys, name):
    def full_disk(result, output_dir):
        raise OSError("disk full")

    monkeypatch.setattr(runner, "save_result", full_disk)

    error = _served_paid_run(monkeypatch, capsys, tmp_path, name)["error"]

    partial = error.rsplit("kept in ", 1)[1].split("; ")[0]
    assert (tmp_path / partial).is_file()


def test_result_file_name_never_holds_a_key(tmp_path):
    stem = runner._file_stem(
        "2026-01-01T00:00:00+00:00", "sk-" + "a" * 20, "0123456789"
    )

    assert "sk-" not in stem
    assert stem.endswith("-01234567")


@pytest.mark.parametrize(
    ("provider", "base_url", "shown"),
    [
        ("openai", "https://proxy.example.com/v1", "https://proxy.example.com/"),
        ("openai_compatible", "https://llm.example.com/v1", "llm.example.com"),
        ("openai", "https://api.openai.com/v1", None),
        ("openai", None, None),
    ],
)
def test_approval_question_names_a_custom_host(tmp_path, provider, base_url, shown):
    model = {"provider": provider, "model": "gpt-test"}
    if base_url:
        model["base_url"] = base_url
    (tmp_path / "benchmark.json").write_text(
        json.dumps({"prompt": "ok", "models": [model]})
    )

    message = _paid_call(tmp_path)["inputRequests"]["paid_run"]["params"]["message"]

    if shown:
        assert f"{provider}/gpt-test at " in message
        assert shown in message
        assert "/v1" not in message
    else:
        assert f"{provider}/gpt-test," in message


def test_declined_answer_claims_no_model_request_only(tmp_path, runs):
    _paid_config(tmp_path)
    question = _paid_call(tmp_path)

    declined = _paid_call(
        tmp_path, question["requestState"], {"paid_run": {"action": "decline"}}
    )

    assert "no model request was sent" in declined["structuredContent"]["error"]


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"prompt": None, "prompts": [{"name": "a", "prompt": "x"}]}, "prompt"),
        (
            {
                "validation": {"exact": "ok"},
                "validation_fixtures": [
                    {"name": "wrong", "response": "no", "expect": "pass"},
                    {"name": "right", "response": "no", "expect": "fail"},
                ],
            },
            "validation fixtures failed",
        ),
        ({"repetitions": 0}, "'repetitions' is 0"),
    ],
)
def test_a_run_that_cannot_start_is_refused_before_the_question(
    tmp_path, discovery, settings, message
):
    config = {
        "prompt": "ok",
        "models": [],
        "discovery": [{"provider": "openai", "limit": 1}],
        **settings,
    }
    if config["prompt"] is None:
        del config["prompt"]
    (tmp_path / "benchmark.json").write_text(json.dumps(config))

    reply = _paid_call(tmp_path)

    assert reply.get("resultType") != "input_required"
    assert message in reply["structuredContent"]["error"]


@pytest.mark.parametrize(
    "provider", ["openai", "openai_compatible"], ids=["override", "no-own-host"]
)
def test_no_key_leaves_for_a_custom_host_before_the_question(
    tmp_path, monkeypatch, provider
):
    sent = []
    monkeypatch.setattr(catalog, "require_http_url", lambda *_: None)
    monkeypatch.setattr(
        catalog, "open_public_url", lambda request, **_: sent.append(request)
    )
    monkeypatch.delenv("TEST_MCP_SECRET", raising=False)
    (tmp_path / ".env.production").write_text("TEST_MCP_SECRET=dummy\n")
    source = {
        "provider": provider,
        "base_url": "https://other.example.com/v1",
        "api_key_env": "TEST_MCP_SECRET",  # pragma: allowlist secret
        "limit": 1,
    }
    _paid_config(tmp_path, discovery=[source])

    reply = _paid_call(tmp_path)

    assert sent == []
    assert reply["isError"] is True
    error = reply["structuredContent"]["error"]
    assert "https://other.example.com/[REDACTED]" in error
    assert "--allow-host other.example.com" in error


@pytest.mark.parametrize("base_url", [None, "https://api.openai.com/v1/"])
def test_the_providers_own_host_is_listed_before_the_question(
    tmp_path, discovery, base_url
):
    source = {"provider": "openai", "limit": 1}
    if base_url:
        source["base_url"] = base_url
    _paid_config(tmp_path, discovery=[source])

    assert _paid_call(tmp_path)["resultType"] == "input_required"


def test_safe_workflow_names_the_swap_target():
    flat = " ".join(mcp.SAFE_WORKFLOW.split())

    assert "pass `to`" in flat
    assert "`--audit-source . --to MODEL`" in flat
    assert "`to` changes only `call_sites` and `call_summary`, never `decision`" in flat


def test_dry_run_plan_refuses_tier_limits_that_fall(tmp_path):
    rates = {"input_cost_per_million": 1, "output_cost_per_million": 1}
    model = {
        "provider": "mock",
        "model": "m",
        "pricing_tiers": [
            {"up_to_input_tokens": 200, **rates},
            {"up_to_input_tokens": 100, **rates},
        ],
    }
    (tmp_path / "benchmark.json").write_text(
        json.dumps({"prompt": "hi", "models": [model]})
    )

    response = _tool_call(tmp_path, "dry_run_plan", {"config": "benchmark.json"})

    assert response["result"]["isError"] is True
    assert "pricing_tiers[1].up_to_input_tokens" in json.dumps(response["result"])


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (
            {"config": "b.json", "output": "x"},
            "unknown argument: output; validate_config accepts: config",
        ),
        ({}, "missing argument: config; validate_config accepts: config"),
        (
            {"path": "b.json"},
            (
                "unknown argument: path; missing argument: config; "
                "validate_config accepts: config"
            ),
        ),
    ],
)
def test_wrong_argument_names_the_key(tmp_path, arguments, message):
    result = _tool_call(tmp_path, "validate_config", arguments)["result"]

    assert result["isError"] is True
    assert result["structuredContent"] == {"error": message}


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("validate_config", {"config": "nope.json"}),
        ("dry_run_plan", {"config": "nope.json"}),
        ("migrate_plan", {"config": "nope.json"}),
        ("verify", {"record": "nope.json"}),
    ],
)
def test_missing_file_reads_plainly(tmp_path, name, arguments):
    result = _tool_call(tmp_path, name, arguments)["result"]

    assert result["structuredContent"]["error"] == (
        "nope.json: No such file or directory"
    )


def test_every_input_is_described():
    inputs = [
        (tool["name"], key, schema)
        for tool in mcp_schema.tools()
        for key, schema in tool["inputSchema"]["properties"].items()
    ]

    assert len(inputs) == 25
    assert [(n, k) for n, k, s in inputs if not s.get("description")] == []


def _listed_tools(root, params):
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": params}
    return mcp._response(request, root)["result"]["tools"]


@pytest.mark.parametrize("params", [{}, {"_meta": META}], ids=["standard", "modern"])
def test_run_preflight_is_marked_destructive_and_not_repeatable(tmp_path, params):
    """A confirmed run spends money, and a repeat spends it again."""
    by_name = {tool["name"]: tool for tool in _listed_tools(tmp_path, params)}

    assert by_name["run_preflight"]["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    }


@pytest.mark.parametrize("params", [{}, {"_meta": META}], ids=["standard", "modern"])
def test_every_tool_has_a_title(tmp_path, params):
    tools = _listed_tools(tmp_path, params)

    titles = [tool.get("title") for tool in tools]
    assert all(isinstance(title, str) and title.strip() for title in titles)
    assert len(set(titles)) == len(tools)
    for tool in tools:
        assert tool["title"] != tool["name"]
        assert "title" not in tool["annotations"]


def test_tools_list_stays_small(tmp_path):
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/list",
        "params": {"_meta": META},
    }

    reply = json.dumps(mcp._response(request, tmp_path), separators=(",", ":"))

    assert len(reply.encode()) <= 16_000
    for tool in mcp_schema.tools():
        assert "required" not in tool["outputSchema"]
        for schema in tool["outputSchema"]["properties"].values():
            assert not {"properties", "items", "required"} & set(schema)


@pytest.mark.parametrize(
    ("params", "digest"),
    [
        (
            {},
            "ea35811225560022c712ed79176f764cbddb291b2f9495a69a12d0f6da328db7",  # pragma: allowlist secret
        ),
        (
            {"_meta": META},
            "78c213b5ae3ff66c91da863a84e7f5b82bb378f809b64b78318738f89fba5ea0",  # pragma: allowlist secret
        ),
    ],
    ids=["standard", "modern"],
)
def test_tools_list_is_unchanged(tmp_path, params, digest):
    """Clients read these bytes: change the digest only with the tool list."""
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": params}

    reply = json.dumps(mcp._response(request, tmp_path), separators=(",", ":"))

    assert hashlib.sha256(reply.encode()).hexdigest() == digest


def test_tool_schema_defaults_match_the_code():
    tools = {tool["name"]: tool for tool in mcp_schema.tools()}
    max_age = tools["verify"]["inputSchema"]["properties"]["max_age_days"]

    assert max_age["description"].endswith(
        f"default {attestation.DEFAULT_MAX_AGE_DAYS}."
    )


_ONCE_CONFIG = {
    "name": "once",
    "prompt": "Reply with ok.",
    "validation": {"exact": "ok"},
    "models": [{"provider": "mock", "model": "local", "response": "ok"}],
}


def _once_calls(workspace):
    (workspace / "b.json").write_text(json.dumps(_ONCE_CONFIG))
    run = _tool(workspace, "run_preflight", {"config": "b.json"})
    (workspace / "r.json").write_text(json.dumps(run["result"]["structuredContent"]))
    return [
        ("validate_config", {"config": "b.json"}, "Config is valid."),
        ("dry_run_plan", {"config": "b.json"}, "Plan: at most "),
        ("run_preflight", {"config": "b.json"}, "Decision: inconclusive"),
        ("diff_baseline", {"baseline": "r.json", "current": "r.json"}, "Comparison: "),
        ("audit_source", {}, "Decision: "),
        ("validate_config", {"config": "nope.json"}, "nope.json: No such file"),
    ]


def test_json_is_sent_once_to_new_clients(tmp_path):
    for name, arguments, start in _once_calls(tmp_path):
        result = _tool(tmp_path, name, arguments, META)["result"]

        (block,) = result["content"]
        assert block["text"].startswith(start), (name, block["text"])
        assert "\n" not in block["text"]
        assert result["structuredContent"]


def test_older_clients_get_both(tmp_path):
    for name, arguments, _ in _once_calls(tmp_path):
        result = _tool(tmp_path, name, arguments)["result"]

        assert json.loads(result["content"][-1]["text"]) == result["structuredContent"]


def test_comparison_line_names_its_warnings(tmp_path):
    saved = {"models": [{"name": "m", "summary": {"valid_output_rate": 1.0}}]}
    (tmp_path / "r.json").write_text(json.dumps(saved))
    arguments = {"baseline": "r.json", "current": "r.json"}

    result = _tool(tmp_path, "diff_baseline", arguments, META)["result"]

    assert result["structuredContent"]["ok"] is True
    assert result["structuredContent"]["warnings"]
    assert result["content"][0]["text"] == (
        "Comparison: ok, with warnings; see warnings."
    )


# Where keys may go. `sent` records every step that reads or sends a key.
@pytest.fixture
def sent(monkeypatch):
    steps = []
    found = {"provider": "mock", "model": "local", "response": "ok"}

    def discover(source, *_):
        steps.append("list")
        return [dict(found)]

    def run(config, **kwargs):
        steps.append("run")
        return {"ok": True}

    monkeypatch.setattr(env, "env_entries", lambda path: steps.append("env") or [])
    monkeypatch.setattr(catalog, "discover_models", discover)
    monkeypatch.setattr(runner, "run_benchmark", run)
    monkeypatch.setattr(runner, "save_result", lambda result, out: out / "r.json")
    return steps


_CONFIRMED = {"confirm_paid_run": True}
_BEDROCK = "https://bedrock-runtime.eu-west-1.amazonaws.com/openai/v1"


def _entry(kind, **entry):
    """A config whose only live entry is one model or one discovery source."""
    if kind == "models":
        return {"models": [{"model": "gpt-test", **entry}], "discovery": []}
    return {"discovery": [{"limit": 1, **entry}]}


def _refusal(reply):
    assert reply["isError"] is True
    error = reply["structuredContent"]["error"]
    assert "nothing was sent" in error
    return error


_OTHER_HOSTS = [
    ("openai", "https://other.example.com/v1"),
    ("openai", "https://api.anthropic.com/v1"),
    ("openai", "https://api.openai.com.example.com/v1"),
    ("openai", "https://api.openai.com@example.com/v1"),
    ("openai", "https://api.openai.com%40example.com/v1"),
    ("openai", ""),
    ("openai_compatible", "https://api.openai.com/v1"),
    ("foundry", "https://res.services.ai.azure.com/openai/v1"),
]


@pytest.mark.parametrize(
    ("kind", "provider", "base_url"),
    [
        (kind, provider, url)
        for kind in ("models", "discovery")
        for provider, url in _OTHER_HOSTS
        # No client can use these two on a model: see the unusable `base_url` tests.
        if kind == "discovery" or (url and "@" not in url)
    ],
)
def test_confirmed_run_refuses_another_host(tmp_path, sent, kind, provider, base_url):
    _paid_config(tmp_path, **_entry(kind, provider=provider, base_url=base_url))

    error = _refusal(_paid_call(tmp_path, arguments=_CONFIRMED))

    assert "--allow-host" in error
    assert "confirm_paid_run" not in error
    assert sent == []


@pytest.mark.parametrize("kind", ["models", "discovery"])
@pytest.mark.parametrize(
    ("provider", "name"),
    [
        ("openai", "ANTHROPIC_API_KEY"),
        ("openai", "GITHUB_TOKEN"),
        ("openai", "TEAM_OPENAI_KEY"),
        ("openai", "openai_api_key"),
        ("openai_compatible", "OPENAI_API_KEY"),
    ],
)
def test_confirmed_run_refuses_another_key_variable(
    tmp_path, sent, kind, provider, name
):
    route = (
        {"base_url": "https://api.example.com/v1"}
        if provider == "openai_compatible"
        else {}
    )
    entry = _entry(kind, provider=provider, api_key_env=name, **route)
    _paid_config(tmp_path, **entry)

    error = _refusal(_paid_call(tmp_path, arguments=_CONFIRMED))

    assert f"{provider} would send the variable '{name}'" in error
    assert f"--allow-key-env {name}" in error
    assert sent == []


@pytest.mark.parametrize(
    ("provider", "route"),
    [
        ("openai_compatible", {}),
        ("acme", {"adapter": "openai_responses"}),
        ("mock", {"adapter": "openai_responses"}),
    ],
)
def test_key_refusal_says_the_provider_has_no_default_variable(
    tmp_path, sent, provider, route
):
    entry = _entry(
        "models",
        provider=provider,
        api_key_env="TEAM_KEY",  # pragma: allowlist secret
        base_url="https://api.example.com/v1",
        **route,
    )
    _paid_config(tmp_path, **entry)

    error = _refusal(_paid_call(tmp_path, arguments=_CONFIRMED))

    assert (
        f"{provider} would send the variable 'TEAM_KEY', but {provider} has no "
        "default key variable" in error
    )
    assert "(any)" not in error
    assert "--allow-key-env TEAM_KEY" in error
    assert sent == []


def test_key_refusal_names_the_providers_default_variable(tmp_path, sent):
    name = "TEAM_KEY"  # pragma: allowlist secret
    _paid_config(tmp_path, **_entry("models", provider="openai", api_key_env=name))

    error = _refusal(_paid_call(tmp_path, arguments=_CONFIRMED))

    assert (
        "openai would send the variable 'TEAM_KEY', not its own (OPENAI_API_KEY)"
        in error
    )
    assert sent == []


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "GITHUB_TOKEN", "TEAM_KEY"])
def test_no_other_key_is_sent_before_the_question(tmp_path, sent, name):
    _paid_config(tmp_path, **_entry("discovery", provider="openai", api_key_env=name))

    error = _refusal(_paid_call(tmp_path))

    assert name in error
    assert "OPENAI_API_KEY" in error
    assert "--allow-key-env" in error
    assert sent == []


def test_an_accepted_answer_does_not_send_another_key(tmp_path, sent):
    source = _entry("discovery", provider="openai", api_key_env="GITHUB_TOKEN")
    _paid_config(tmp_path, **source)

    _refusal(_paid_call(tmp_path, "any-token"))

    assert sent == []


@pytest.mark.parametrize(
    "key",
    [
        {},
        {"api_key_env": "OPENAI_API_KEY"},  # pragma: allowlist secret
        {"api_key_env": None},
        {"api_key_env": ""},
    ],
)
def test_the_providers_own_key_is_listed_before_the_question(
    tmp_path, sent, monkeypatch, key
):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    _paid_config(tmp_path, **_entry("discovery", provider="openai", **key))

    assert _paid_call(tmp_path)["resultType"] == "input_required"
    assert sent == ["env", "list"]


def test_one_refused_source_stops_every_listing(tmp_path, sent):
    good = {"provider": "openai", "limit": 1}
    bad = {**good, "api_key_env": "GITHUB_TOKEN"}  # pragma: allowlist secret
    _paid_config(tmp_path, discovery=[good, bad])

    _refusal(_paid_call(tmp_path))

    assert sent == []


def test_custom_host_and_other_key_are_both_named(tmp_path, sent):
    source = {
        "provider": "openai",
        "base_url": "https://other.example.com/v1",
        "api_key_env": "GITHUB_TOKEN",  # pragma: allowlist secret
    }
    _paid_config(tmp_path, **_entry("discovery", **source))

    error = _refusal(_paid_call(tmp_path))

    assert "--allow-host other.example.com" in error
    assert "--allow-key-env GITHUB_TOKEN" in error


def _closing(workspace, sent, entries):
    """The refusal of a confirmed run of these models, and its text after
    `nothing was sent. `."""
    models = [{"model": "gpt-test", **entry} for entry in entries]
    _paid_config(workspace, models=models, discovery=[])

    error = _refusal(_paid_call(workspace, arguments=_CONFIRMED))

    assert sent == []
    return error, error.split("nothing was sent. ")[1]


_ASK = "Ask the person who starts the server to restart it with "
_OR_ASK = ", or ask the person who starts the server to restart it with "
_LAST = ". No tool argument or config can allow this"
_PROXY = "https://proxy.example.com/v1"
_TEAM = "TEAM_KEY"  # pragma: allowlist secret


@pytest.mark.parametrize(
    ("entry", "flags"),
    [
        (
            {"base_url": _PROXY, "api_key_env": _TEAM},
            "--allow-host proxy.example.com --allow-key-env TEAM_KEY",
        ),
        (
            {"provider": "foundry", "base_url": _PROXY},
            "--allow-host proxy.example.com",
        ),
        (
            {
                "provider": "acme",
                "adapter": "openai_responses",
                "base_url": _PROXY,
                "api_key_env": _TEAM,
            },
            "--allow-host proxy.example.com --allow-key-env TEAM_KEY",
        ),
        (
            {
                "provider": "mock",
                "adapter": "openai_responses",
                "base_url": _PROXY,
                "api_key_env": _TEAM,
            },
            "--allow-host proxy.example.com --allow-key-env TEAM_KEY",
        ),
    ],
)
def test_refusal_without_own_values_only_names_the_flags(tmp_path, sent, entry, flags):
    entry = {"provider": "openai_compatible", **entry}

    error, closing = _closing(tmp_path, sent, [entry])

    assert closing == f"{_ASK}{flags}{_LAST}"
    assert "own host" not in error
    assert "own key variable" not in error
    if "base_url" in entry:
        assert f"but {entry['provider']} has no host of its own" in error


@pytest.mark.parametrize(
    ("entries", "advice", "flags"),
    [
        (
            [{"provider": "openai", "base_url": _PROXY, "api_key_env": _TEAM}],
            "openai's own host and key variable",
            "--allow-host proxy.example.com --allow-key-env TEAM_KEY",
        ),
        (
            [{"provider": "openai", "api_key_env": _TEAM}],
            "openai's own key variable",
            "--allow-key-env TEAM_KEY",
        ),
        (
            [{"provider": "bedrock", "base_url": _PROXY}],
            "bedrock's own host",
            "--allow-host proxy.example.com",
        ),
        (
            [
                {"provider": "openai", "api_key_env": _TEAM},
                {"provider": "xai", "base_url": _PROXY},
            ],
            "openai's own key variable and xai's own host",
            "--allow-key-env TEAM_KEY --allow-host proxy.example.com",
        ),
    ],
)
def test_refusal_advises_the_providers_own_values(
    tmp_path, sent, entries, advice, flags
):
    _, closing = _closing(tmp_path, sent, entries)

    assert closing == f"Use {advice}{_OR_ASK}{flags}{_LAST}"


def test_mixed_refusal_is_right_for_each_provider(tmp_path, sent):
    entries = [
        {"provider": "openai", "api_key_env": _TEAM},
        {
            "provider": "openai_compatible",
            "base_url": _PROXY,
            "api_key_env": _TEAM,
        },
    ]

    error, closing = _closing(tmp_path, sent, entries)

    assert "openai would send the variable 'TEAM_KEY'" in error
    assert "openai_compatible would send the variable 'TEAM_KEY'" in error
    assert closing == (
        f"Use openai's own key variable{_OR_ASK}--allow-key-env TEAM_KEY. For the "
        "rest, ask that person to restart it with --allow-host proxy.example.com "
        f"--allow-key-env TEAM_KEY{_LAST}"
    )


def test_mixed_refusal_of_one_provider_advises_only_its_key(tmp_path, sent):
    entry = {"provider": "foundry", "base_url": _PROXY, "api_key_env": _TEAM}

    _, closing = _closing(tmp_path, sent, [entry])

    assert closing == (
        f"Use foundry's own key variable{_OR_ASK}--allow-key-env TEAM_KEY. For the "
        "rest, ask that person to restart it with --allow-host "
        f"proxy.example.com{_LAST}"
    )


def test_refusal_leaves_out_what_the_server_allows(tmp_path, sent, monkeypatch):
    monkeypatch.setattr(mcp, "_ALLOWED", {"--allow-host proxy.example.com"})
    entry = {"provider": "openai", "base_url": _PROXY, "api_key_env": _TEAM}

    error, closing = _closing(tmp_path, sent, [entry])

    assert "would send to" not in error
    assert closing == (
        f"Use openai's own key variable{_OR_ASK}--allow-key-env TEAM_KEY{_LAST}"
    )


def test_approval_question_names_another_key_variable(tmp_path, sent):
    models = [
        {
            "provider": "openai",
            "model": "a",
            "api_key_env": "TEAM_OPENAI_KEY",  # pragma: allowlist secret
        },
        {
            "provider": "openai",
            "model": "b",
            "api_key_env": "OPENAI_API_KEY",  # pragma: allowlist secret
        },
        {
            "provider": "openai_compatible",
            "model": "c",
            "base_url": "https://llm.example.com/v1",
            "api_key_env": "sk-" + "a" * 20,  # pragma: allowlist secret
        },
    ]
    _paid_config(tmp_path, models=models, discovery=[])

    message = _paid_call(tmp_path)["inputRequests"]["paid_run"]["params"]["message"]

    assert "openai/a with the key in 'TEAM_OPENAI_KEY'" in message
    assert "openai/b," in message
    assert (
        "openai_compatible/c at https://llm.example.com/[REDACTED]"
        " with the key in '[REDACTED]'"
    ) in message


@pytest.mark.parametrize("kind", ["models", "discovery"])
def test_bedrock_host_is_the_providers_own(tmp_path, sent, kind):
    _paid_config(tmp_path, **_entry(kind, provider="bedrock", base_url=_BEDROCK))

    reply = _paid_call(tmp_path, arguments=_CONFIRMED)

    # A Bedrock source cannot list models, so only the gate is at stake there.
    assert "--allow-host" not in json.dumps(reply)


@pytest.mark.parametrize(
    "base_url",
    [
        _BEDROCK.replace(".com/", ".com.example.com/"),
        _BEDROCK.replace("https:", "http:"),
        _BEDROCK.replace("/openai/v1", "/other"),
    ],
)
def test_a_look_alike_bedrock_route_is_refused(tmp_path, sent, base_url):
    _paid_config(tmp_path, **_entry("models", provider="bedrock", base_url=base_url))

    _refusal(_paid_call(tmp_path, arguments=_CONFIRMED))

    assert sent == []


def _served_call(monkeypatch, capsys, workspace, flags, arguments):
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "run_preflight",
            "arguments": {"config": "benchmark.json", **arguments},
        },
    }
    monkeypatch.setattr(sys, "stdin", [json.dumps(call)])
    mcp.main(["--workspace", str(workspace), *flags])
    return json.loads(capsys.readouterr().out)["result"]


@pytest.mark.parametrize("kind", ["models", "discovery"])
def test_server_flags_allow_a_host_and_a_key(tmp_path, sent, monkeypatch, capsys, kind):
    monkeypatch.setattr(mcp, "_ALLOWED", set())
    monkeypatch.setenv("TEAM_KEY", "test")  # a discovery source needs its key set
    source = {
        "provider": "openai_compatible",
        "base_url": "https://LLM.example.com:8443/v1",
        "api_key_env": "TEAM_KEY",  # pragma: allowlist secret
    }
    _paid_config(tmp_path, **_entry(kind, **source))
    flags = [
        *("--allow-host", "unused.example.com"),
        *("--allow-host", "llm.Example.com"),
        *("--allow-key-env", "OTHER_KEY"),
        *("--allow-key-env", "TEAM_KEY"),
    ]

    reply = _served_call(monkeypatch, capsys, tmp_path, flags, _CONFIRMED)

    assert reply["isError"] is False
    assert sent[0] == "env"
    assert sent[-1] == "run"


@pytest.mark.parametrize(
    "extra", [{"allow_host": ["other.example.com"]}, {"allow_key_env": ["TEAM_KEY"]}]
)
def test_config_cannot_widen_the_list(tmp_path, sent, extra):
    source = _entry("models", provider="openai", api_key_env="TEAM_KEY")
    _paid_config(tmp_path, **source, **extra)

    reply = _paid_call(tmp_path, arguments=_CONFIRMED)
    argument = _tool_call(
        tmp_path, "run_preflight", {"config": "benchmark.json", **extra}
    )

    assert reply["isError"] is True
    assert argument["result"]["isError"] is True
    assert f"unknown argument: {next(iter(extra))};" in json.dumps(argument)
    assert sent == []


@pytest.mark.parametrize("arguments", [{}, _CONFIRMED])
def test_a_mock_row_that_sends_is_not_free(tmp_path, sent, arguments):
    model = {
        "provider": "mock",
        "model": "local",
        "adapter": "openai_responses",
        "base_url": "https://other.example.com/v1",
        "api_key_env": "GITHUB_TOKEN",  # pragma: allowlist secret
    }
    _paid_config(tmp_path, models=[model], discovery=[])

    reply = _tool_call(
        tmp_path, "run_preflight", {"config": "benchmark.json", **arguments}
    )["result"]

    assert reply["isError"] is True
    assert sent == []


@pytest.mark.parametrize(
    "models",
    [[], [{"name": "m", "summary": {"success_rate": 1.0, "valid_output_rate": 1.0}}]],
    ids=["empty", "model"],
)
def test_mcp_diff_is_not_ok_when_no_model_is_in_both(tmp_path, models):
    (tmp_path / "e.json").write_text('{"models": []}')
    (tmp_path / "c.json").write_text(json.dumps({"models": models}))
    arguments = {"baseline": "e.json", "current": "c.json"}
    result = _tool(tmp_path, "diff_baseline", arguments)["result"]
    report = result["structuredContent"]
    assert (result["isError"], report["ok"]) == (False, False)
    assert "nothing was compared: no model is in both results" in report["warnings"]


_NETWORK_VARIABLES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)
_FILE_KEY = "dummy-file-key-0001"


@pytest.fixture
def transport(monkeypatch):
    """Each request a paid call sends, with the environment it was sent in.

    A listing is answered with one model; a model request is refused with a
    reply that echoes its authorization header.
    """
    sent = []

    def send(request, **_):
        authorization = request.get_header("Authorization")
        sent.append(
            {
                "authorization": authorization,
                # Only these: a failure must not print the whole environment.
                "environ": {
                    name: value for name, value in os.environ.items() if name in names
                },
                "thread": threading.current_thread(),
            }
        )
        if request.full_url.endswith("/models"):
            return io.BytesIO(b'{"data": [{"id": "gpt-test"}]}')
        raise urllib.error.HTTPError(
            request.full_url,
            400,
            "bad request",
            Message(),
            io.BytesIO(f"echo {authorization}".encode()),
        )

    for module in (catalog, adapter_base):
        monkeypatch.setattr(module, "require_http_url", lambda *_, **__: None)
    monkeypatch.setattr(catalog, "open_public_url", send)
    monkeypatch.setattr("llm_preflight.transport.open_public_url", send)
    names = ["OPENAI_API_KEY", "SSLKEYLOGFILE", "REQUEST_METHOD"]
    names += [name for name, _ in github_actions.GITHUB_VARIABLES]
    for name in _NETWORK_VARIABLES:
        names += [name, name.lower()]
    for name in names:
        monkeypatch.delenv(name, raising=False)
    return sent


def _keyed_run(workspace, lines, *, confirmed, **settings):
    """A live call whose key, and `lines`, are only in the env file."""
    text = "".join(f"{line}\n" for line in [f"OPENAI_API_KEY={_FILE_KEY}", *lines])
    (workspace / ".env.production").write_text(text)
    _paid_config(workspace, **settings)
    return _paid_call(workspace, arguments=_CONFIRMED if confirmed else None)


@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize(
    "name", [*_NETWORK_VARIABLES, "https_proxy", "No_Proxy", "Ssl_Cert_File"]
)
def test_env_file_cannot_set_a_proxy_or_certificate(
    tmp_path, transport, name, confirmed
):
    reply = _keyed_run(
        tmp_path,
        [f"{name}=http://dummy.invalid:1", "SSL_CERT_DIR=/dummy/certs"],
        confirmed=confirmed,
        models=[{"provider": "openai", "model": "gpt-test"}],
    )

    assert transport == []
    assert reply["isError"] is True
    error = reply["content"][0]["text"]
    assert name in error
    assert "SSL_CERT_DIR" in error
    assert ".env.production" in error
    assert "nothing was sent" in error
    assert "dummy.invalid" not in json.dumps(reply)
    assert "/dummy/certs" not in json.dumps(reply)
    assert _FILE_KEY not in json.dumps(reply)
    assert str(tmp_path) not in error


@pytest.mark.parametrize("confirmed", [False, True])
def test_env_file_sets_nothing_but_keys(tmp_path, transport, confirmed):
    lines = [
        "SSLKEYLOGFILE=keys.log",
        "REQUEST_METHOD=GET",
        "GITHUB_REPOSITORY=dummy/dummy",
        "GITHUB_WORKFLOW=dummy",
        "GITHUB_RUN_ID=1",
        "GITHUB_RUN_ATTEMPT=1",
        f"GITHUB_SHA={'0' * 40}",
        "GITHUB_SERVER_URL=https://github.com",
    ]

    reply = _keyed_run(tmp_path, lines, confirmed=confirmed)

    names = {line.partition("=")[0] for line in lines} | {"OPENAI_API_KEY"}
    assert transport
    assert all(names.isdisjoint(request["environ"]) for request in transport)
    if confirmed:
        assert reply["structuredContent"].get("ci") is None


def test_env_file_key_is_still_sent(tmp_path, transport):
    reply = _keyed_run(tmp_path, [], confirmed=True, concurrency=2, repetitions=2)

    assert {request["authorization"] for request in transport} == {
        f"Bearer {_FILE_KEY}"
    }
    assert any(
        request["thread"] is not threading.main_thread() for request in transport
    )
    assert "echo Bearer" in json.dumps(reply)
    assert _FILE_KEY not in json.dumps(reply)


@pytest.mark.parametrize("confirmed", [False, True])
def test_the_servers_own_proxy_still_applies(
    monkeypatch, tmp_path, transport, confirmed
):
    monkeypatch.setenv("HTTPS_PROXY", "http://server.invalid:1")

    _keyed_run(tmp_path, ["HTTPS_PROXY=http://file.invalid:1"], confirmed=confirmed)

    assert transport
    assert {request["environ"]["HTTPS_PROXY"] for request in transport} == {
        "http://server.invalid:1"
    }
    transport.clear()
    reply = _keyed_run(
        tmp_path, ["https_proxy=http://file.invalid:1"], confirmed=confirmed
    )
    assert transport == []
    assert "https_proxy" in reply["content"][0]["text"]


def test_a_variable_named_as_a_key_stays_a_key(monkeypatch, tmp_path, transport):
    monkeypatch.setattr(mcp, "_ALLOWED", {"--allow-key-env SSLKEYLOGFILE"})
    model = {
        "provider": "openai",
        "model": "gpt-test",
        "api_key_env": "SSLKEYLOGFILE",  # pragma: allowlist secret
    }

    _keyed_run(
        tmp_path,
        ["SSLKEYLOGFILE=dummy-named-key-0002"],
        confirmed=True,
        discovery=[],
        models=[model],
    )

    assert {request["authorization"] for request in transport} == {
        "Bearer dummy-named-key-0002"
    }
    assert all("SSLKEYLOGFILE" not in request["environ"] for request in transport)


@pytest.mark.parametrize("ending", ["success", "refusal", "exception"])
def test_file_keys_are_gone_after_the_call(monkeypatch, tmp_path, transport, ending):
    lines = ["HTTPS_PROXY=http://dummy.invalid:1"] if ending == "refusal" else []
    if ending == "exception":

        def fail(*_, **__):
            raise RuntimeError("boom")

        monkeypatch.setattr(runner, "paid_run", fail)

    reply = _keyed_run(tmp_path, lines, confirmed=True)

    assert reply["isError"] is (ending != "success")
    assert redaction.credential_from_env("OPENAI_API_KEY") is None


def test_validate_config_and_dry_run_plan_refuse_an_unknown_provider(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        json.dumps({"prompt": "hi", "models": [{"provider": "opnai", "model": "m"}]})
    )
    arguments = {"config": "benchmark.json"}

    checked = _tool_call(tmp_path, "validate_config", arguments)["result"]
    planned = _tool_call(tmp_path, "dry_run_plan", arguments)["result"]

    assert checked["structuredContent"]["ok"] is False
    assert "unsupported provider 'opnai'" in json.dumps(checked)
    assert planned["isError"] is True
    assert "unsupported provider 'opnai'" in json.dumps(planned)


@pytest.mark.parametrize("confirmed", [True, False], ids=["confirmed", "asked"])
def test_run_preflight_refuses_an_unsupported_provider(
    tmp_path, monkeypatch, confirmed
):
    _paid_config(
        tmp_path,
        models=[
            {"provider": "openai", "model": "gpt-test"},
            {"provider": "opnai", "model": "m"},
        ],
        discovery=[],
    )
    sent = []
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url", lambda *a, **k: sent.append(1)
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: sent.append(1))
    arguments = {"confirm_paid_run": True} if confirmed else {}

    result = _paid_call(tmp_path, arguments=arguments)

    assert result["isError"] is True
    assert "unsupported provider 'opnai'" in result["content"][0]["text"]
    assert sent == []
    assert not (tmp_path / "results").exists()


def test_run_preflight_refuses_a_discovery_source_with_no_base_url(
    tmp_path, monkeypatch
):
    _paid_config(tmp_path, discovery=[{"provider": "openai_compatible", "limit": 1}])
    sent: list = []
    monkeypatch.setattr(catalog, "open_public_url", lambda *a, **k: sent.append(1))

    result = _paid_call(tmp_path, arguments={"confirm_paid_run": True})

    assert result["isError"] is True
    assert "requires base_url" in result["content"][0]["text"]
    assert sent == []
    assert not (tmp_path / "results").exists()


@pytest.mark.parametrize("data", [None, [{}], [{"id": None}], "x"])
def test_run_preflight_refuses_a_malformed_openrouter_listing(
    data, tmp_path, monkeypatch
):
    _paid_config(tmp_path, discovery=[{"provider": "openrouter", "limit": 1}])
    monkeypatch.setattr(catalog, "_get_json", lambda *a, **k: {"data": data})
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")

    result = _paid_call(tmp_path, arguments={"confirm_paid_run": True})

    assert result["isError"] is True
    assert "openrouter catalog listing is malformed" in result["content"][0]["text"]
    assert not (tmp_path / "results").exists()


def test_run_preflight_reads_no_source_when_a_later_one_is_refused(
    tmp_path, monkeypatch
):
    sources = [
        {"provider": "openai", "limit": 1, "api_key_env": None},
        {"provider": "openai", "limit": 0},
    ]
    _paid_config(tmp_path, discovery=sources)
    sent: list = []
    monkeypatch.setattr(catalog, "open_public_url", lambda *a, **k: sent.append(1))

    result = _paid_call(tmp_path, arguments={"confirm_paid_run": True})

    assert result["isError"] is True
    assert "positive 'limit'" in result["content"][0]["text"]
    assert sent == []


@pytest.mark.parametrize(
    ("refused", "message"),
    [
        ({"provider": "openai", "limit": 1}, "'OPENAI_API_KEY' is not set"),
        (
            {"provider": "openai", "limit": 1, "api_key_env": None, "exclude": "("},
            "invalid exclude regex",
        ),
    ],
    ids=["unset-key", "bad-regex"],
)
def test_run_preflight_reads_no_source_before_refusing_a_key_or_regex(
    tmp_path, monkeypatch, refused, message
):
    good = {"provider": "openai", "limit": 1, "api_key_env": None}
    _paid_config(tmp_path, discovery=[good, refused])
    sent: list = []
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(catalog, "open_public_url", lambda *a, **k: sent.append(1))

    result = _paid_call(tmp_path, arguments={"confirm_paid_run": True})

    assert result["isError"] is True
    assert message in result["content"][0]["text"]
    assert sent == []


NO_ROUTE_REFUSAL = "model 'bad' requires base_url for provider 'openai_compatible'"


def _no_route_config(tmp_path):
    config = {
        "prompt": "hi",
        "models": [
            {"provider": "mock", "model": "good", "response": "ok"},
            {"provider": "openai_compatible", "model": "bad"},
        ],
    }
    (tmp_path / "benchmark.json").write_text(json.dumps(config))


@pytest.mark.parametrize(
    "arguments", [{"confirm_paid_run": True}, {}], ids=["confirmed", "asked"]
)
def test_run_preflight_refuses_a_model_with_no_base_url(tmp_path, arguments):
    _no_route_config(tmp_path)
    asks = {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {}}}

    response = _tool(
        tmp_path,
        "run_preflight",
        {"config": "benchmark.json", **arguments},
        meta={**META, **asks},
    )

    result = response["result"]
    assert result["isError"] is True
    assert NO_ROUTE_REFUSAL in result["content"][0]["text"]
    assert not (tmp_path / "results").exists()


def test_validate_config_refuses_a_model_with_no_base_url(tmp_path):
    _no_route_config(tmp_path)

    content = _validate(tmp_path)

    assert content["ok"] is False
    assert NO_ROUTE_REFUSAL in json.dumps(content["checks"])


UNUSABLE_REFUSAL = "model 'bad' has a base_url that cannot be used: "


def _unusable_route_config(tmp_path, base_url, provider="openai_compatible"):
    config = {
        "prompt": "hi",
        "models": [
            {"provider": "mock", "model": "good", "response": "ok"},
            {"provider": provider, "model": "bad", "base_url": base_url},
        ],
    }
    (tmp_path / "benchmark.json").write_text(json.dumps(config))


_UNUSABLE_ROUTES = pytest.mark.parametrize(
    ("provider", "base_url"),
    [
        ("openai_compatible", "https://localhost/v1"),
        ("openai_compatible", "https://api.example.com/[REDACTED]"),
        ("openai", "https://api.openai.com@example.com/v1"),
        ("openai", ""),
    ],
    ids=["localhost", "masked", "user-name", "empty"],
)


@_UNUSABLE_ROUTES
@pytest.mark.parametrize(
    "arguments", [{"confirm_paid_run": True}, {}], ids=["confirmed", "asked"]
)
def test_run_preflight_refuses_an_unusable_base_url(
    tmp_path, arguments, provider, base_url
):
    _unusable_route_config(tmp_path, base_url, provider)

    result = _paid_call(tmp_path, arguments=arguments)

    assert result["isError"] is True
    assert UNUSABLE_REFUSAL in result["content"][0]["text"]
    assert not (tmp_path / "results").exists()


@_UNUSABLE_ROUTES
def test_validate_config_refuses_an_unusable_base_url(tmp_path, provider, base_url):
    _unusable_route_config(tmp_path, base_url, provider)

    content = _validate(tmp_path)

    assert content["ok"] is False
    assert UNUSABLE_REFUSAL in json.dumps(content["checks"])


@_UNUSABLE_ROUTES
def test_dry_run_plan_refuses_an_unusable_base_url(tmp_path, provider, base_url):
    _unusable_route_config(tmp_path, base_url, provider)

    response = _tool(tmp_path, "dry_run_plan", {"config": "benchmark.json"})

    assert response["result"]["isError"] is True
    assert UNUSABLE_REFUSAL in response["result"]["content"][0]["text"]


_NOT_TEXT = (
    "typed-decision and other non-text catalogue types are incompatible "
    "with the text smoke adapter: openai:"
)
_NO_MODELS = "model discovery returned no models"
_TEXT_ROW = {"provider": "openai", "model": "gpt-test"}
_EMBEDDING_ROW = {"provider": "openai", "model": "embed", "catalog_type": "embedding"}


@pytest.fixture
def listed(monkeypatch):
    """The rows discovery returns, and no client may be created for them."""
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    rows = []
    monkeypatch.setattr(
        catalog, "discover_models", lambda source, *_: [dict(row) for row in rows]
    )
    created = []
    monkeypatch.setattr(runner, "create_client", lambda *args: created.append(args))
    yield rows
    assert created == []


@pytest.mark.parametrize(
    ("rows", "settings", "refusal"),
    [
        ([], {}, _NO_MODELS),
        ([_EMBEDDING_ROW], {}, _NOT_TEXT + "embed"),
        ([_TEXT_ROW, _EMBEDDING_ROW], {}, _NOT_TEXT + "embed"),
        (
            [],
            {"models": [{"provider": "openai", "model": "jev-1"}], "discovery": []},
            _NOT_TEXT + "jev-1",
        ),
    ],
    ids=["no-models", "non-text", "mixed", "configured"],
)
def test_a_run_with_no_text_model_is_refused_before_the_question(
    tmp_path, listed, rows, settings, refusal
):
    listed.extend(rows)
    _paid_config(tmp_path, **settings)

    reply = _paid_call(tmp_path)

    assert reply["isError"] is True
    assert reply["structuredContent"]["error"] == refusal
    assert reply.get("resultType") != "input_required"
    assert not (tmp_path / "results").exists()


@pytest.mark.parametrize(
    ("rows", "refusal"),
    [([], _NO_MODELS), ([_EMBEDDING_ROW], _NOT_TEXT + "embed")],
    ids=["no-models", "non-text"],
)
def test_confirmed_run_keeps_the_same_refusal(tmp_path, listed, rows, refusal):
    listed.extend(rows)
    _paid_config(tmp_path)

    reply = _paid_call(tmp_path, arguments={"confirm_paid_run": True})

    assert reply["isError"] is True
    assert reply["structuredContent"]["error"] == refusal
    assert not list((tmp_path / "results").glob("*.json"))


def test_accepted_answer_is_refused_when_discovery_turns_empty(tmp_path, listed):
    listed.append(_TEXT_ROW)
    _paid_config(tmp_path)
    question = _paid_call(tmp_path)
    listed.clear()

    reply = _paid_call(tmp_path, question["requestState"])

    assert reply["isError"] is True
    assert reply["structuredContent"]["error"] == _NO_MODELS
    assert not (tmp_path / "results").exists()


def test_run_preflight_is_inconclusive_without_a_qwen_write_count(
    monkeypatch, tmp_path
):
    choice = {"delta": {"content": "ok"}, "finish_reason": "stop"}
    usage = {"prompt_tokens": 3000, "completion_tokens": 20}
    body = f"data: {json.dumps({'choices': [choice], 'usage': usage})}\n\n".encode()
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url", lambda *_a, **_k: io.BytesIO(body)
    )
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )
    model = {
        "provider": "qwen",
        "model": "qwen3.8-max",
        "input_cost_per_million": 2.0,
        "output_cost_per_million": 6.0,
    }
    options = {"prompt_cache_options": {"mode": "implicit"}}
    config = {
        "prompt": "hi",
        "repetitions": 1,
        "warmups": 0,
        "request": {"provider_options": options},
        "models": [model],
    }
    (tmp_path / "benchmark.json").write_text(json.dumps(config))

    result = _tool_call(
        tmp_path,
        "run_preflight",
        {"config": "benchmark.json", "confirm_paid_run": True},
    )["result"]

    assert result["isError"] is False, result["content"]
    content = result["structuredContent"]
    assert content["decision"]["state"] == "inconclusive"
    coverage = content["models"][0]["summary"]["cost_coverage"]
    assert coverage["unreported_cache_write_requests"] == 1


def test_dry_run_plan_refuses_an_overlay_gemini_4_price_with_no_write_rate(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2027, 1, 12))
    overlay = tmp_path / ".llm-preflight" / "models.json"
    overlay.parent.mkdir()
    row = {
        "input_cost_per_million": 7.0,
        "output_cost_per_million": 9.0,
        "as_of": "2027-01-10",
        "source_url": "https://example.com/models",
    }
    overlay.write_text(
        json.dumps(
            {"schema_version": 1, "prices": {"gemini": {"gemini-4-carbon": row}}}
        )
    )
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "max_estimated_cost_usd": 1,
                "models": [{"provider": "gemini", "model": "gemini-4-carbon"}],
            }
        )
    )

    result = _tool(tmp_path, "dry_run_plan", {"config": "benchmark.json"})["result"]

    assert result["structuredContent"]["ok"] is False
