import io
import json
import os
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from mcp_helpers import META, _serve, _tool, _tool_call, _validate

from llm_preflight import (
    clock,
    env,
    mcp,
    mcp_schema,
    redaction,
    retirements,
    runner,
)
from llm_preflight.commands import run as run_command
from llm_preflight.retirements import retirement_report
from llm_preflight.scan.audit import audit_source


@pytest.mark.parametrize(
    ("method", "payload_key"),
    [
        ("server/discover", "supportedVersions"),
        ("tools/list", "tools"),
        ("resources/list", "resources"),
        ("resources/read", "contents"),
    ],
)
def test_modern_cacheable_results_have_private_zero_ttl(tmp_path, method, payload_key):
    params = {"_meta": META}
    if method == "resources/read":
        params["uri"] = mcp.SAFE_WORKFLOW_URI
    response = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, tmp_path
    )

    result = response["result"]
    assert payload_key in result
    assert type(result["ttlMs"]) is int
    assert result["ttlMs"] == 0
    assert result["cacheScope"] == "private"
    assert result["resultType"] == "complete"


@pytest.mark.parametrize("method", ["tools/list", "resources/list", "resources/read"])
def test_standard_cacheable_results_keep_legacy_shape(tmp_path, method):
    params = {"uri": mcp.SAFE_WORKFLOW_URI} if method == "resources/read" else {}
    response = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, tmp_path
    )

    assert "result" in response
    assert {"ttlMs", "cacheScope", "resultType"}.isdisjoint(response["result"])


def test_mcp_live_run_uses_a_workspace_contained_config_env_reference(tmp_path):
    config_path = tmp_path / "benchmark.json"
    config = {
        "env_file": "credentials/team.env",
        "prompt": "Reply with ok.",
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
    }
    config_path.write_text(json.dumps(config))

    assert mcp._env_path({}, config_path, tmp_path, config) == (
        tmp_path / "credentials/team.env"
    )


def test_standard_mcp_clients_negotiate_any_initialize_version_and_discover_tools(
    tmp_path,
):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "Reply with ok.",
                "validation": {"exact": "ok"},
                "models": [{"provider": "mock", "model": "local", "response": "ok"}],
            }
        )
    )
    initialized = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "agent", "version": "1.0"},
            },
        },
        tmp_path,
    )
    initialized_with_2026_metadata = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {
                "protocolVersion": "2099-01-01",
                "_meta": {"io.modelcontextprotocol/protocolVersion": "2099-01-01"},
            },
        },
        tmp_path,
    )
    listed = mcp._response(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        tmp_path,
    )
    plan = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )

    assert initialized["result"]["protocolVersion"] == "2025-06-18"
    assert initialized_with_2026_metadata["result"]["protocolVersion"] == "2025-06-18"
    instructions = initialized["result"]["instructions"]
    assert "report the dry_run_plan `retirements` decision" in instructions
    assert "`fail` for a retired model" in instructions
    assert "`inconclusive` for a retiring model or a stale snapshot row" in instructions
    assert [tool["name"] for tool in listed["result"]["tools"]] == [
        "audit_source",
        "validate_config",
        "dry_run_plan",
        "run_preflight",
        "diff_baseline",
        "verify",
        "gate",
        "migrate_plan",
        "draft_contract",
    ]
    assert "resultType" not in listed["result"]
    assert plan["result"]["isError"] is False
    assert "resultType" not in plan["result"]


def test_standard_mcp_ping_returns_an_empty_result(tmp_path):
    response = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}, tmp_path
    )

    assert response["result"] == {}


def test_standard_mcp_describes_safe_tools_and_exposes_the_safe_workflow(tmp_path):
    initialized = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
        },
        tmp_path,
    )
    tools = mcp._response(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        tmp_path,
    )
    resources = mcp._response(
        {"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
        tmp_path,
    )
    workflow = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "resources/read",
            "params": {"uri": "llm-preflight://guides/safe-workflow"},
        },
        tmp_path,
    )

    assert initialized["result"]["capabilities"] == {"tools": {}, "resources": {}}
    by_name = {tool["name"]: tool for tool in tools["result"]["tools"]}
    for name in ("validate_config", "dry_run_plan", "diff_baseline"):
        assert by_name[name]["annotations"] == {
            "readOnlyHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        }
        schema = by_name[name]["outputSchema"]
        assert schema["type"] == "object"
        assert schema["properties"]["error"] == {"type": "string"}
    assert by_name["audit_source"]["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    assert by_name["audit_source"]["inputSchema"] == {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Workspace-relative file or folder; default the workspace."
                ),
            },
            "all": {
                "type": "boolean",
                "description": (
                    "Return every reference and finding, as the CLI --all does; "
                    "without it a list of more than 25 is cut to its 25 most "
                    "severe, most severe first."
                ),
            },
            "to": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "A model ID to judge every call of its provider against, as "
                    "the CLI --to does; without it each call is judged against its "
                    "own model or the named replacement."
                ),
            },
        },
        "additionalProperties": False,
    }
    migrate_schema = by_name["migrate_plan"]["outputSchema"]["properties"]
    assert migrate_schema["paid_requests_made"] == {"const": 0}
    assert migrate_schema["smoke"] == {"type": "null"}
    assert by_name["run_preflight"]["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    }
    for name, fields in (
        ("validate_config", {"ok", "name", "models", "checks"}),
        ("dry_run_plan", {"ok", "budget_limits", "retirements", "pricing_ledger"}),
        ("run_preflight", {"decision", "models", "result_path"}),
    ):
        assert fields <= set(by_name[name]["outputSchema"]["properties"])
    assert resources["result"]["resources"] == [
        {
            "uri": "llm-preflight://guides/safe-workflow",
            "name": "safe-workflow",
            "title": "Safe LLM Preflight Workflow",
            "description": "No-spend-first workflow and explicit paid-run boundary.",
            "mimeType": "text/markdown",
        }
    ]
    content = workflow["result"]["contents"][0]
    assert content["uri"] == "llm-preflight://guides/safe-workflow"
    assert "dry_run_plan" in content["text"]
    assert "confirm_paid_run: true" in content["text"]
    assert "application's prompt and response contract" in " ".join(
        content["text"].split()
    )
    assert "llm-preflight report" in content["text"]


def test_mcp_config_applies_model_aliases_and_provider_presets(tmp_path):
    path = tmp_path / "benchmark.json"
    path.write_text(
        json.dumps(
            {
                "prompt": "Reply with ok.",
                "aliases": {
                    "local": {
                        "provider": "mock",
                        "model": "local",
                        "response": "ok",
                    }
                },
                "models": ["local"],
                "presets": ["low-latency"],
            }
        )
    )

    config = mcp._config(path)

    assert config["models"][0]["provider"] == "mock"
    assert config["request"]["temperature"] == 0
    assert config["request"]["max_output_tokens"] == 256


def test_discover_and_mock_tools_are_modern_and_read_only(tmp_path):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "Reply with ok.",
                "validation": {"exact": "ok"},
                "models": [{"provider": "mock", "model": "local", "response": "ok"}],
            }
        )
    )
    discover = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "server/discover",
            "params": {"_meta": META},
        },
        tmp_path,
    )
    listed = mcp._response(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"_meta": META}},
        tmp_path,
    )
    plan = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "_meta": META,
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )
    assert discover["result"]["supportedVersions"] == ["2026-07-28"]
    assert [tool["name"] for tool in listed["result"]["tools"]] == [
        "audit_source",
        "validate_config",
        "dry_run_plan",
        "run_preflight",
        "diff_baseline",
        "verify",
        "gate",
        "migrate_plan",
        "draft_contract",
    ]
    assert plan["result"]["isError"] is False
    assert plan["result"]["structuredContent"]["pricing_coverage"]["summary"] == {
        "selected": 1,
        "billable": 0,
        "exempt": 1,
        "priced": 0,
        "undated": 0,
        "stale": 0,
        "unknown": 0,
    }


def test_dry_run_plan_carries_the_same_retirement_report_as_the_cli(
    tmp_path, monkeypatch
):
    url = "https://example.test/deprecations"
    monkeypatch.setattr(
        retirements,
        "PUBLIC_RETIREMENTS",
        {
            ("openai", "gpt-gone"): {
                "status": "deprecated",
                "retirement_date": "2026-10-01",
                "replacement": "gpt-new",
                "as_of": "2026-10-01",
                "source_url": url,
            },
            ("openai", "gpt-new"): {
                "status": "active",
                "as_of": "2026-10-01",
                "source_url": url,
            },
        },
    )
    monkeypatch.setattr(clock, "today_utc", lambda: date(2026, 10, 9))
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {"prompt": "hi", "models": [{"provider": "openai", "model": "gpt-gone"}]}
        )
    )

    plan = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )

    content = plan["result"]["structuredContent"]
    assert plan["result"]["isError"] is False
    assert content["ok"] is True
    expected = retirement_report(
        [{"provider": "openai", "model": "gpt-gone"}], date(2026, 10, 9)
    )
    expected["models"][0].update(
        data_source="bundled",
        data_age_days=8,
        replacement_chain=[{"model": "gpt-new", "status": "active"}],
    )
    assert content["retirements"] == expected
    assert content["retirements"]["decision"] == "fail"
    assert content["retirements"]["next_commands"] == [
        'llm-preflight --quick "<your prompt>" --models openai:gpt-gone,openai:gpt-new --dry-run'
    ]


@pytest.mark.parametrize("key", ["max_requests", "max_estimated_cost_usd"])
@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), pytest.param(10**400, id="huge-int")]
)
def test_dry_run_plan_rejects_a_non_finite_cap(tmp_path, key, value):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                key: value,
                "models": [
                    {
                        "provider": "mock",
                        "model": "m",
                        "response": "ok",
                        "input_cost_per_million": 1,
                        "output_cost_per_million": 1,
                    }
                ],
            }
        )
    )

    result = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )["result"]

    assert result["isError"] is True
    assert key in json.dumps(result) and "must be" in json.dumps(result)
    assert "NaN" not in json.dumps(result.get("structuredContent", {}))


def test_dry_run_plan_refuses_a_provider_options_output_limit(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "request": {"provider_options": {"max_completion_tokens": 32000}},
                "models": [{"provider": "openai", "model": "gpt-4.1"}],
            }
        )
    )

    result = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )["result"]

    assert result["isError"] is True
    assert "request.max_output_tokens" in json.dumps(result)


def test_dry_run_plan_refuses_a_config_with_no_measured_request(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "repetitions": 0,
                "models": [{"provider": "mock", "model": "m", "response": "ok"}],
            }
        )
    )

    result = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )["result"]

    assert result["isError"] is True
    assert "'repetitions' is 0" in json.dumps(result)


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("validate_config", {}),
        ("dry_run_plan", {}),
        ("run_preflight", {"confirm_paid_run": True}),
    ],
)
def test_preset_model_id_is_refused_over_mcp(monkeypatch, tmp_path, name, arguments):
    model = {"provider": "openrouter", "model": "vendor/model@preset/x"}
    (tmp_path / "benchmark.json").write_text(
        json.dumps({"prompt": "hi", "models": [model]})
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    sent = []
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url",
        lambda *args, **kwargs: sent.append(args),
    )

    result = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": name,
                "arguments": {"config": "benchmark.json", **arguments},
            },
        },
        tmp_path,
    )["result"]

    assert "names an OpenRouter preset" in json.dumps(result)
    if name == "validate_config":
        assert result["structuredContent"]["ok"] is False
    else:
        assert result["isError"] is True
    assert sent == []


def test_dry_run_plan_refuses_several_completions(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "request": {"provider_options": {"n": 4}},
                "models": [{"provider": "openai", "model": "gpt-4.1"}],
            }
        )
    )

    result = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )["result"]

    assert result["isError"] is True
    assert "provider_options n must be 1" in json.dumps(result)


@pytest.mark.parametrize(("cap", "ok"), [(1, False), (6, True)])
def test_dry_run_plan_breach_sets_ok_false(tmp_path, cap, ok):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "repetitions": 3,
                "warmups": 0,
                "max_requests": cap,
                "models": [{"provider": "mock", "model": "m", "response": "ok"}],
            }
        )
    )

    plan = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )

    content = plan["result"]["structuredContent"]
    assert plan["result"]["isError"] is False
    assert content["ok"] is ok
    assert content["possible_requests"] == 6
    assert content["budget_limits"]["max_requests"] == cap
    assert content["budget_limits"]["violations"] == (
        [] if ok else ["possible requests 6 exceed max_requests 1"]
    )


def test_mcp_retirement_report_carries_valid_until(tmp_path, monkeypatch):
    provider, model = next(iter(retirements.PUBLIC_RETIREMENTS))
    monkeypatch.setattr(clock, "today_utc", lambda: date(2026, 10, 9))
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [{"provider": provider, "model": model}],
            }
        )
    )
    plan = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )
    snapshot = plan["result"]["structuredContent"]["retirements"]["snapshot"]
    reviewed = date.fromisoformat(
        retirements.PUBLIC_RETIREMENTS[(provider, model)]["as_of"]
    )
    assert snapshot["valid_until"] == (reviewed + timedelta(days=30)).isoformat()


def test_dry_run_plan_omits_a_next_command_whose_replacement_is_already_selected(
    tmp_path, monkeypatch
):
    url = "https://example.test/deprecations"
    monkeypatch.setattr(
        retirements,
        "PUBLIC_RETIREMENTS",
        {
            ("openai", "gpt-gone"): {
                "status": "deprecated",
                "retirement_date": "2026-10-01",
                "replacement": "gpt-new",
                "as_of": "2026-10-01",
                "source_url": url,
            },
            ("openai", "gpt-new"): {
                "status": "active",
                "as_of": "2026-10-01",
                "source_url": url,
            },
        },
    )
    monkeypatch.setattr(clock, "today_utc", lambda: date(2026, 10, 9))
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [
                    {"provider": "openai", "model": "gpt-gone"},
                    {"provider": "openai", "model": "gpt-new"},
                ],
            }
        )
    )

    plan = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )

    content = plan["result"]["structuredContent"]
    assert content["retirements"]["decision"] == "fail"
    gone = content["retirements"]["models"][0]
    assert gone["next_step"] == (
        f"provider names gpt-new as the replacement; it is already in this plan ({url})"
    )
    assert "next_command" not in gone
    assert content["retirements"]["next_commands"] == []


def test_live_run_requires_paid_confirmation(tmp_path):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"ok","models":[{"provider":"openai","model":"gpt-test"}]}'
    )
    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "_meta": {
                    **META,
                    "io.modelcontextprotocol/clientCapabilities": {"elicitation": {}},
                },
                "name": "run_preflight",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )
    assert response["result"]["resultType"] == "input_required"


def test_elicitation_request_state_is_an_opaque_token(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        '{"prompt":"ok","models":[{"provider":"openai","model":"gpt-test"}]}'
    )

    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "_meta": {
                    **META,
                    "io.modelcontextprotocol/clientCapabilities": {"elicitation": {}},
                },
                "name": "run_preflight",
                "arguments": {
                    "config": "benchmark.json",
                    "env_file": "credentials/approved.env",
                },
            },
        },
        tmp_path,
    )

    result = response["result"]
    assert result["resultType"] == "input_required"
    assert result["inputRequests"]["paid_run"]["params"]["requestedSchema"] == {
        "type": "object",
        "properties": {"confirm": {"type": "boolean"}},
        "required": ["confirm"],
    }
    # An opaque token: nothing about the run is read back from the client.
    assert "approved.env" not in result["requestState"]


def test_live_run_without_elicitation_returns_a_protocol_capability_error(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        '{"prompt":"ok","models":[{"provider":"openai","model":"gpt-test"}]}'
    )
    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "_meta": META,
                "name": "run_preflight",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )
    assert response["error"]["code"] == -32021


def test_standard_live_run_without_confirmation_returns_a_remedy(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        '{"prompt":"ok","models":[{"provider":"openai","model":"gpt-test"}]}'
    )
    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "run_preflight",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )

    assert response["result"]["isError"] is True
    assert "confirm_paid_run" in response["result"]["content"][0]["text"]


def test_unconfirmed_live_run_loads_the_env_file_for_the_question(
    monkeypatch, tmp_path
):
    (tmp_path / "benchmark.json").write_text(
        '{"prompt":"ok","models":[{"provider":"openai","model":"gpt-test"}]}'
    )
    (tmp_path / ".env.production").write_text("TEST_MCP_SECRET=must-not-load\n")
    monkeypatch.delenv("TEST_MCP_SECRET", raising=False)
    loaded = []
    monkeypatch.setattr(env, "env_entries", lambda path: loaded.append(path) or [])

    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "_meta": {
                    **META,
                    "io.modelcontextprotocol/clientCapabilities": {"elicitation": {}},
                },
                "name": "run_preflight",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )

    assert response["result"]["resultType"] == "input_required"
    assert loaded == [tmp_path / ".env.production"]


def test_default_live_env_symlink_must_stay_in_the_mcp_workspace(monkeypatch, tmp_path):
    (tmp_path / "benchmark.json").write_text(
        '{"prompt":"ok","models":[{"provider":"openai","model":"gpt-test"}]}'
    )
    outside = tmp_path.parent / "outside.env"
    outside.write_text("TEST_MCP_SECRET=must-not-load\n")
    (tmp_path / ".env.production").symlink_to(outside)
    monkeypatch.delenv("TEST_MCP_SECRET", raising=False)
    monkeypatch.setattr(runner, "run_benchmark", lambda config: {"unexpected": config})

    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "run_preflight",
                "arguments": {
                    "config": "benchmark.json",
                    "confirm_paid_run": True,
                },
            },
        },
        tmp_path,
    )

    assert response["result"]["isError"] is True
    assert (
        "path must stay within the MCP workspace"
        in response["result"]["content"][0]["text"]
    )
    assert "TEST_MCP_SECRET" not in os.environ


def test_explicit_live_env_symlink_must_stay_in_the_mcp_workspace(
    monkeypatch, tmp_path
):
    (tmp_path / "benchmark.json").write_text(
        '{"prompt":"ok","models":[{"provider":"openai","model":"gpt-test"}]}'
    )
    outside = tmp_path.parent / "outside.env"
    outside.write_text("TEST_MCP_SECRET=must-not-load\n")
    (tmp_path / "credentials.env").symlink_to(outside)
    monkeypatch.delenv("TEST_MCP_SECRET", raising=False)
    monkeypatch.setattr(runner, "run_benchmark", lambda config: {"unexpected": config})

    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "run_preflight",
                "arguments": {
                    "config": "benchmark.json",
                    "env_file": "credentials.env",
                    "confirm_paid_run": True,
                },
            },
        },
        tmp_path,
    )

    assert response["result"]["isError"] is True
    assert (
        "path must stay within the MCP workspace"
        in response["result"]["content"][0]["text"]
    )
    assert "TEST_MCP_SECRET" not in os.environ


def test_mock_run_never_loads_the_env_file(monkeypatch, tmp_path):
    (tmp_path / "benchmark.json").write_text(
        '{"prompt":"ok","validation":{"exact":"ok"},'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )
    (tmp_path / ".env.production").write_text("TEST_MCP_SECRET=must-not-load\n")
    monkeypatch.delenv("TEST_MCP_SECRET", raising=False)
    loaded = []
    monkeypatch.setattr(env, "env_entries", lambda path: loaded.append(path) or [])

    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "run_preflight",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )

    assert response["result"]["isError"] is False
    assert loaded == []
    assert response["result"]["structuredContent"]["decision"] == {
        "schema_version": 1,
        "state": "inconclusive",
        "reason_code": "degraded_evidence",
        "reason": "Evidence is degraded; resolve blocking warnings before using this result.",
        "safe_next_command": f"llm-preflight {tmp_path / 'benchmark.json'} --doctor --json",
        "blocking_warnings": ["Mock-only runs do not provide live-provider evidence."],
    }


def test_mcp_returns_a_tool_error_for_current_pricing_gate_failures(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        '{"prompt":"ok","require_current_pricing":true,'
        '"models":[{"provider":"openai","model":"unpriced"}]}'
    )

    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "run_preflight",
                "arguments": {
                    "config": "benchmark.json",
                    "confirm_paid_run": True,
                },
            },
        },
        tmp_path,
    )

    assert response["result"]["isError"] is True
    assert "pricing coverage is incomplete" in response["result"]["content"][0]["text"]


def test_confirmed_live_run_enforces_request_and_cost_caps(monkeypatch, tmp_path):
    (tmp_path / "benchmark.json").write_text(
        '{"prompt":"ok","max_requests":1,'
        '"models":[{"provider":"openai","model":"a"},'
        '{"provider":"openai","model":"b"}]}'
    )
    monkeypatch.setattr(
        runner,
        "run_benchmark",
        lambda config: (_ for _ in ()).throw(AssertionError("budget gate skipped")),
    )

    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "run_preflight",
                "arguments": {
                    "config": "benchmark.json",
                    "confirm_paid_run": True,
                },
            },
        },
        tmp_path,
    )

    assert response["result"]["isError"] is True
    assert "max_requests" in response["result"]["content"][0]["text"]


def test_run_preflight_counts_hosted_tool_requests(monkeypatch, tmp_path):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "ok",
                "repetitions": 1,
                "warmups": 0,
                "request": {"provider_options": {"plugins": [{"id": "web"}]}},
                "models": [
                    {
                        "provider": "openai",
                        "model": "priced-model",
                        "input_cost_per_million": 1,
                        "output_cost_per_million": 2,
                    }
                ],
            }
        )
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-value")
    body = (
        b'data: {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}], '
        b'"usage": {"prompt_tokens": 100, "completion_tokens": 20}}\n\n'
        b"data: [DONE]\n"
    )
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url",
        lambda request, timeout: io.BytesIO(body),
    )
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )

    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "run_preflight",
                "arguments": {"config": "benchmark.json", "confirm_paid_run": True},
            },
        },
        tmp_path,
    )

    result = response["result"]["structuredContent"]
    assert not response["result"]["isError"], result
    summary = result["models"][0]["summary"]
    assert result["decision"]["state"] == "inconclusive"
    assert summary["estimated_cost_usd"] is None
    assert summary["cost_coverage"]["unpriced_hosted_tool_requests"] == 1


def test_tool_schema_rejects_unknown_arguments(tmp_path):
    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "_meta": META,
                "name": "validate_config",
                "arguments": {"config": "benchmark.json", "unexpected": True},
            },
        },
        tmp_path,
    )
    assert response["result"]["isError"] is True
    assert "unknown argument: unexpected" in json.dumps(response)


def test_non_object_params_return_a_protocol_error(tmp_path):
    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
            "params": [],
        },
        tmp_path,
    )

    assert response["error"]["code"] == -32602


def test_stdio_server_negotiates_any_version_then_handles_discovery(tmp_path):
    process = subprocess.Popen(
        [sys.executable, "-m", "llm_preflight.mcp", "--workspace", str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(
        '{"jsonrpc":"2.0","id":1,"method":"initialize","params":'
        '{"protocolVersion":"2024-11-05","capabilities":{},'
        '"clientInfo":{"name":"agent","version":"1.0"}}}\n'
    )
    process.stdin.write(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "server/discover",
                "params": {"_meta": META},
            }
        )
        + "\n"
    )
    process.stdin.close()
    first = json.loads(process.stdout.readline())
    second = json.loads(process.stdout.readline())
    process.wait(timeout=60)  # a hang guard, not a speed check
    assert first["result"]["protocolVersion"] == "2025-06-18"
    assert second["result"]["supportedVersions"] == ["2026-07-28"]


def test_agent_guidance_reports_the_retirement_decision_that_ok_does_not_reflect():
    root = Path(__file__).parent.parent
    skill = (root / "plugins/llm-preflight/skills/llm-preflight/SKILL.md").read_text()
    guide = (root / "docs/automation/mcp.md").read_text()

    for text in (mcp.SAFE_WORKFLOW, skill, guide):
        step = " ".join(text.split())
        assert "`retirements` decision" in step
        assert "`fail` means a selected model is retired" in step
        assert (
            "`inconclusive` means one is retiring, its snapshot row is stale, "
            "or it is an `alias_unmapped`" in step
        )
        assert "`ok: false` means" in step and "`budget_limits.violations`" in step
    for text in (mcp.SAFE_WORKFLOW, skill):
        assert "`ok` does not reflect it." in " ".join(text.split())
    assert "`ok` stays `true` for a retired model" in " ".join(guide.split())


def test_agent_guidance_reports_pricing_warnings_including_owner_price_ignored(
    tmp_path,
):
    root = Path(__file__).parent.parent
    skill = (root / "plugins/llm-preflight/skills/llm-preflight/SKILL.md").read_text()
    guide = (root / "docs/automation/mcp.md").read_text()
    coding_agents = (root / "docs/automation/coding-agents.md").read_text()
    instructions = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, tmp_path
    )["result"]["instructions"]

    for text in (
        mcp.SAFE_WORKFLOW,
        skill,
        guide,
        coding_agents,
        instructions,
    ):
        step = " ".join(text.split())
        assert "Report `pricing_warnings` too, including `owner_price_ignored`" in step
        assert "an owner price the bundled snapshot replaced" in step


def test_dry_run_plan_returns_the_cli_dry_run_plan_for_the_same_config(
    tmp_path, monkeypatch, capsys
):
    from llm_preflight import cli

    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 10, 9))
    monkeypatch.setattr(clock, "today_utc", lambda: date(2026, 10, 9))
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "name": "parity",
                "prompt": "Reply with ok.",
                "presets": ["json"],
                "request": {"max_output_tokens": 64},
                "save_responses": "failures",
                "stop_on": "any-fail",
                "models": [
                    {"provider": "mock", "model": "local", "response": "ok"},
                    {"provider": "anthropic", "model": "claude-3-haiku-20240307"},
                    {
                        "provider": "openai_compatible",
                        "model": "router",
                        "base_url": "https://router.example.test/SENTINELPATH/v1",
                        "headers": {"X-Title": "parity"},
                    },
                ],
            }
        )
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--dry-run", "--json", "--no-env-file"],
    )
    cli.main()
    cli_plan = json.loads(capsys.readouterr().out)

    content = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )["result"]["structuredContent"]

    mcp_only = {"ok", "pricing_ledger", "pricing_fingerprint"}
    assert set(content) - set(cli_plan) == mcp_only
    assert {key: content[key] for key in cli_plan} == cli_plan
    assert cli_plan["configuration_warnings"]
    assert cli_plan["retirements"]["decision"] == "fail"


@pytest.mark.parametrize(
    ("name", "json_type"),
    [
        ("review", "string"),
        (None, "null"),
    ],
)
def test_validate_config_name_schema_accepts_every_preserved_json_name(
    tmp_path, name, json_type
):
    config = {
        "name": name,
        "prompt": "Reply with ok.",
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
    }
    (tmp_path / "benchmark.json").write_text(json.dumps(config))
    tools = mcp._response({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, tmp_path)
    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "validate_config",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )

    result = response["result"]
    assert result["isError"] is False
    assert result["structuredContent"] == {
        "ok": True,
        "name": name,
        "models": 1,
        "checks": [],
    }
    schema = next(
        tool["outputSchema"]
        for tool in tools["result"]["tools"]
        if tool["name"] == "validate_config"
    )
    assert json_type in schema["properties"]["name"]["type"]


AUDIT_URL = "https://example.test/deprecations"
AUDIT_TABLE = {
    ("openai", "gpt-gone"): {
        "status": "retired",
        "retirement_date": "2026-06-01",
        "replacement": "gpt-new",
        "as_of": "2026-10-01",
        "source_url": AUDIT_URL,
    },
    ("openai", "gpt-new"): {
        "status": "active",
        "as_of": "2026-10-01",
        "source_url": AUDIT_URL,
    },
}


def _audit(workspace, arguments, meta=None):
    params = {"name": "audit_source", "arguments": arguments}
    if meta is not None:
        params["_meta"] = meta
    return mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        workspace,
    )


@pytest.fixture
def audit_snapshot(monkeypatch):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", AUDIT_TABLE)
    monkeypatch.setattr(clock, "today_utc", lambda: date(2026, 10, 9))


def test_audit_source_reports_a_retired_model_in_a_workspace_without_a_config(
    tmp_path, audit_snapshot
):
    (tmp_path / "app.py").write_text('model = "gpt-gone"\nnext = "gpt-new"\n')

    result = _audit(tmp_path, {})["result"]

    content = result["structuredContent"]
    assert result["isError"] is False
    assert content["decision"] == "fail"
    assert content["root"] == str(tmp_path)
    assert content["network_accessed"] is False
    assert content["files_scanned"] == 1
    assert [
        (item["path"], item["line"], item["model"]) for item in content["references"]
    ] == [("app.py", 1, "gpt-gone"), ("app.py", 2, "gpt-new")]
    assert content["references"][0]["retirement"]["status"] == "retired"
    assert content["next_commands"] == [
        'llm-preflight --quick "<your prompt>" --models openai:gpt-gone,openai:gpt-new --dry-run'
    ]
    assert [block["type"] for block in result["content"]] == ["text", "text"]
    assert result["content"][0]["text"].startswith(
        "Decision: fail — 1 file audited; 2 model references: "
        "1 retired, 0 retiring or stale, 0 unknown. Oldest bundled row "
    )
    assert json.loads(result["content"][1]["text"]) == content


def test_audit_source_tool_resolves_alias(tmp_path, monkeypatch):
    table = {
        ("anthropic", "claude-opus-4-1-20250805"): {
            "status": "retired",
            "retirement_date": "2026-06-01",
            "as_of": "2026-10-01",
            "source_url": AUDIT_URL,
        },
        ("openai", "gpt-5-2025-08-07"): {
            "status": "deprecated",
            "retirement_date": "2026-12-11",
            "as_of": "2026-10-01",
            "source_url": AUDIT_URL,
        },
    }
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", table)
    monkeypatch.setattr(clock, "today_utc", lambda: date(2026, 10, 9))
    (tmp_path / "app.py").write_text('a = "claude-opus-4-1"\nb = "gpt-5"\n')

    result = _audit(tmp_path, {})["result"]

    assert result["isError"] is False
    by_model = {
        item["model"]: item["retirement"]
        for item in result["structuredContent"]["references"]
    }
    assert by_model["claude-opus-4-1"]["status"] == "retired"
    assert by_model["claude-opus-4-1"]["matched_id"] == "claude-opus-4-1-20250805"
    assert by_model["gpt-5"]["status"] == "alias_unmapped"
    assert by_model["gpt-5"]["alias_candidates"] == ["gpt-5-2025-08-07"]
    assert result["structuredContent"]["decision"] == "fail"


def test_audit_source_matches_the_cli_json_and_first_text_line(
    tmp_path, audit_snapshot, monkeypatch, capsys
):
    from llm_preflight import cli

    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 10, 9))
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text('a = "gpt-gone"\nb = "gpt-mystery"\n')
    (tmp_path / "models.yaml").write_text("model: gpt-new\n")
    (tmp_path / "blob.json").write_bytes('{"model": "gpt-gone"}'.encode("utf-16"))
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--json"]
    )
    cli.main()
    cli_json = json.loads(capsys.readouterr().out)
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path)])
    cli.main()
    cli_first_line = capsys.readouterr().out.splitlines()[0]

    result = _audit(tmp_path, {})["result"]

    extra = {"limit", "omitted", "counts"}
    assert {
        k: v for k, v in result["structuredContent"].items() if k not in extra
    } == cli_json
    assert cli_json["files_unreadable"] == 1
    assert result["content"][0]["text"] == cli_first_line


@pytest.mark.parametrize(
    ("path", "decision"),
    [
        ("src", "fail"),
        ("src/app.py", "fail"),
        ("docs", "none"),
        ("empty", "inconclusive"),
    ],
)
def test_audit_source_audits_a_workspace_relative_directory_or_file(
    tmp_path, audit_snapshot, path, decision
):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text('a = "gpt-gone"\n')
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "models.json").write_text('{"model": "gpt-mystery"}\n')
    (tmp_path / "empty").mkdir()

    result = _audit(tmp_path, {"path": path})["result"]

    assert result["isError"] is False
    assert result["structuredContent"]["root"] == str(tmp_path / path)
    assert result["structuredContent"]["decision"] == decision


def test_audit_source_that_reads_nothing_is_inconclusive(tmp_path, audit_snapshot):
    (tmp_path / "README.md").write_text('model = "gpt-gone"\n')

    result = _audit(tmp_path, {})["result"]

    content = result["structuredContent"]
    assert result["isError"] is False
    assert content["files_scanned"] == 0
    assert content["references"] == []
    assert content["decision"] == "inconclusive"
    assert result["content"][0]["text"].startswith(
        "Decision: inconclusive — nothing was audited: "
    )


@pytest.mark.parametrize("escape", ["..", "../outside", "absolute", "linked"])
def test_audit_source_never_reads_outside_the_workspace(
    tmp_path, audit_snapshot, escape
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "app.py").write_text('a = "gpt-gone"\n')
    (workspace / "linked").symlink_to(outside, target_is_directory=True)
    path = str(outside) if escape == "absolute" else escape

    response = _audit(workspace, {"path": path})

    result = response["result"]
    assert result["isError"] is True
    assert set(result["structuredContent"]) == {"error"}
    assert result["structuredContent"]["error"] in {
        "path must stay within the MCP workspace",
        "paths must be relative to the MCP workspace",
    }
    assert "gpt-gone" not in json.dumps(response)


def test_audit_source_of_a_missing_path_is_a_tool_error(tmp_path, audit_snapshot):
    result = _audit(tmp_path, {"path": "missing"}, META)["result"]

    assert result["isError"] is True
    assert result["resultType"] == "complete"
    assert "audit source path does not exist" in result["structuredContent"]["error"]


def _write_references(tmp_path, retired, unknown):
    lines = [f'u{i} = "gpt-mystery-{i}"' for i in range(unknown)]
    lines += [f'r{i} = "gpt-gone"' for i in range(retired)]
    (tmp_path / "app.py").write_text("\n".join(lines) + "\n")


def test_audit_source_caps_references_and_findings_at_the_limit(
    tmp_path, audit_snapshot
):
    _write_references(tmp_path, retired=30, unknown=30)

    result = _audit(tmp_path, {})["result"]

    content = result["structuredContent"]
    assert len(content["references"]) == 25
    assert len(content["findings"]) == 25
    assert content["limit"] == 25
    assert content["omitted"] == {
        "references": 35,
        "findings": 35,
        "unresolved": 0,
        "call_sites": 0,
    }
    assert content["counts"]["references"] == 60
    assert content["counts"]["findings"] == 60
    assert content["counts"]["by_status"] == {"retired": 30, "unknown": 30}
    assert content["decision"] == "fail"
    assert json.loads(result["content"][1]["text"]) == content


def test_audit_source_capped_result_lists_retired_before_unknown(
    tmp_path, audit_snapshot
):
    _write_references(tmp_path, retired=3, unknown=30)

    content = _audit(tmp_path, {})["result"]["structuredContent"]

    statuses = [item["retirement"]["status"] for item in content["references"]]
    assert statuses[:3] == ["retired"] * 3
    assert statuses[3:] == ["unknown"] * 22
    lines = [item["line"] for item in content["references"][3:]]
    assert lines == sorted(lines)
    finding_statuses = [item["retirement"]["status"] for item in content["findings"]]
    assert finding_statuses[:3] == ["retired"] * 3
    assert finding_statuses[3:] == ["unknown"] * 22


def test_audit_source_at_the_limit_omits_nothing(tmp_path, audit_snapshot):
    _write_references(tmp_path, retired=0, unknown=25)
    at_limit = _audit(tmp_path, {})["result"]["structuredContent"]
    assert at_limit["omitted"] == {
        "references": 0,
        "findings": 0,
        "unresolved": 0,
        "call_sites": 0,
    }
    assert len(at_limit["references"]) == 25

    (tmp_path / "empty").mkdir()
    nothing = _audit(tmp_path, {"path": "empty"})["result"]["structuredContent"]
    assert nothing["omitted"] == {
        "references": 0,
        "findings": 0,
        "unresolved": 0,
        "call_sites": 0,
    }
    assert nothing["counts"] == {"references": 0, "findings": 0, "by_status": {}}


def test_audit_source_all_returns_every_reference_and_finding(tmp_path, audit_snapshot):
    _write_references(tmp_path, retired=30, unknown=30)

    result = _audit(tmp_path, {"all": True})["result"]

    content = result["structuredContent"]
    assert len(content["references"]) == 60
    assert len(content["findings"]) == 60
    assert content["limit"] is None
    assert content["omitted"] == {
        "references": 0,
        "findings": 0,
        "unresolved": 0,
        "call_sites": 0,
    }
    assert content["counts"]["references"] == 60
    cli_json = json.loads(json.dumps(audit_source(tmp_path, today=date(2026, 10, 9))))
    extra = {"limit", "omitted", "counts"}
    assert {k: v for k, v in content.items() if k not in extra} == cli_json
    assert [block["type"] for block in result["content"]] == ["text", "text"]
    assert result["content"][0]["text"].startswith("Decision: fail")
    assert json.loads(result["content"][1]["text"]) == content


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_audit_source_rejects_a_non_boolean_all(tmp_path, value):
    result = _audit(tmp_path, {"all": value})["result"]
    assert result["isError"] is True
    assert "all must be a boolean" in result["structuredContent"]["error"]


@pytest.mark.parametrize("arguments", [{"ci": True}, {"path": ".", "ci": True}])
def test_audit_source_rejects_arguments_outside_its_schema(tmp_path, arguments):
    result = _audit(tmp_path, arguments)["result"]
    assert result["isError"] is True
    assert "unknown argument: ci" in result["structuredContent"]["error"]


def test_audit_source_on_the_2026_path_is_complete(tmp_path, audit_snapshot):
    (tmp_path / "app.py").write_text('a = "gpt-new"\n')

    result = _audit(tmp_path, {"path": "."}, META)["result"]

    assert result["isError"] is False
    assert result["resultType"] == "complete"
    assert result["structuredContent"]["decision"] == "pass"


def test_audit_source_opens_no_network_connection(
    tmp_path, audit_snapshot, monkeypatch
):
    import socket

    def refuse(*args, **kwargs):
        raise AssertionError("audit_source opened a network connection")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    (tmp_path / "app.py").write_text('a = "gpt-gone"\n')

    result = _audit(tmp_path, {})["result"]

    assert result["isError"] is False
    assert result["structuredContent"]["network_accessed"] is False


def test_agent_guidance_starts_a_repository_without_a_config_with_audit_source(
    tmp_path,
):
    root = Path(__file__).parent.parent
    skill = (root / "plugins/llm-preflight/skills/llm-preflight/SKILL.md").read_text()
    guide = (root / "docs/automation/mcp.md").read_text()
    instructions = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, tmp_path
    )["result"]["instructions"]

    for text in (mcp.SAFE_WORKFLOW, skill, guide, instructions):
        step = " ".join(text.split())
        assert "audit_source" in step
        assert "no benchmark config" in step
        assert "`pass`" in step
        assert "only literal model IDs" in step
    assert "| `audit_source` |" in guide


def test_audit_source_result_is_utf8_text_for_a_name_that_is_not(
    tmp_path, audit_snapshot, non_utf8_file_names
):
    (tmp_path / os.fsdecode(b"bad\xff.py")).write_text('q = "gpt-gone"\n')

    response = _audit(tmp_path, {})

    result = response["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["decision"] == "fail"
    assert result["structuredContent"]["references"][0]["path"] == "bad\\xff.py"
    # A lone surrogate cannot be encoded, so this fails on any escaped byte.
    json.dumps(response, ensure_ascii=False).encode("utf-8")


def test_audit_source_redacts_secret_like_paths_as_the_cli_json_does(
    tmp_path, audit_snapshot, monkeypatch, capsys
):
    from llm_preflight import cli

    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 10, 9))
    (tmp_path / "sk-demo").mkdir()
    (tmp_path / "sk-demo" / "app.py").write_text('a = "gpt-gone"\n')
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--json"]
    )
    cli.main()
    cli_json = json.loads(capsys.readouterr().out)

    content = _audit(tmp_path, {})["result"]["structuredContent"]

    assert cli_json["references"][0]["path"] == "[REDACTED]/app.py"
    assert content["references"][0]["path"] == "[REDACTED]/app.py"
    for text in (
        (Path(__file__).parent.parent / "docs/automation/mcp.md").read_text(),
        (Path(__file__).parent.parent / "CHANGELOG.md").read_text(),
    ):
        assert "with secret-like strings redacted" in " ".join(text.split())


# Proof-of-preflight tools

PROOF_GITHUB = {
    "GITHUB_REPOSITORY": "acme/app",
    "GITHUB_WORKFLOW": "preflight",
    "GITHUB_RUN_ID": "4425592351",
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_SHA": "d20ace7968ba43c0219f62d71334c1095bab1602",
    "GITHUB_SERVER_URL": "https://github.com",
}
PROOF_CONFIG = {
    "name": "proof",
    "prompt": "Reply with ok.",
    "validation": {"exact": "ok"},
    "prompts": [{"name": "json", "prompt": "Return JSON.", "validation": {}}],
    "models": [{"provider": "mock", "model": "local", "response": "ok"}],
    "repetitions": 1,
    "warmups": 0,
}


def _cli(monkeypatch, capsys, *arguments):
    from llm_preflight import cli

    monkeypatch.setattr(sys, "argv", ["llm-preflight", *map(str, arguments)])
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    else:
        code = 0
    return code, capsys.readouterr().out


@pytest.fixture
def proof_workspace(tmp_path, monkeypatch, capsys):
    """A workspace with a config and the record of a mock run of it, run and
    attested in the same GitHub Actions run."""

    for name in PROOF_GITHUB:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "benchmark.json").write_text(json.dumps(PROOF_CONFIG))
    with monkeypatch.context() as scoped:
        for name, value in PROOF_GITHUB.items():
            scoped.setenv(name, value)
        code, _ = _cli(
            monkeypatch,
            capsys,
            "benchmark.json",
            "--prompt",
            "json",
            "--output-dir",
            "results",
        )
        assert code == 3
        (result,) = (tmp_path / "results").glob("*.json")
        # The verifier's clock is the run's own date, so freshness never
        # depends on when the suite runs.
        ran = date.fromisoformat(json.loads(result.read_text())["timestamp"][:10])
        monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: ran)
        monkeypatch.setattr(clock, "today_utc", lambda: ran)
        assert _cli(monkeypatch, capsys, "attest", result)[0] == 0
    return tmp_path


def _record_name(workspace):
    (record,) = (workspace / "results").glob("*.preflight.json")
    return record.relative_to(workspace).as_posix()


@pytest.mark.parametrize("meta", [None, META], ids=["standard", "2026"])
def test_verify_returns_the_cli_json_and_first_text_line(
    proof_workspace, monkeypatch, capsys, meta
):
    record = _record_name(proof_workspace)
    _, cli_json = _cli(
        monkeypatch, capsys, "verify", proof_workspace / record, "--json"
    )
    _, cli_text = _cli(monkeypatch, capsys, "verify", proof_workspace / record)

    result = _tool(proof_workspace, "verify", {"record": record}, meta)["result"]

    assert result["isError"] is False
    assert result["structuredContent"] == json.loads(cli_json)
    assert result["content"][0]["text"] == cli_text.splitlines()[0]
    assert result["content"][0]["text"] == "Verify: integrity intact; freshness fresh."
    if meta is None:
        assert json.loads(result["content"][1]["text"]) == result["structuredContent"]
    else:
        assert len(result["content"]) == 1
    assert ("resultType" in result) is (meta is not None)


def test_verify_tool_returns_the_price_source_of_a_route(proof_workspace):
    record = _record_name(proof_workspace)
    path = proof_workspace / record
    data = json.loads(path.read_text())
    (routes,) = (
        item["annotations"]["routes"]
        for item in data["predicate"]["configuration"]
        if item["name"] == "llm-preflight/routes"
    )
    routes[0]["priceSource"] = "overlay"
    path.write_text(json.dumps(data))

    result = _tool(proof_workspace, "verify", {"record": record})["result"]

    assert result["structuredContent"]["routes"][0]["price_source"] == "overlay"


@pytest.mark.parametrize(
    "checked_at", ["9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00"]
)
def test_verify_tool_reports_an_unconvertible_checked_at_as_an_integrity_problem(
    proof_workspace, checked_at
):
    record = _record_name(proof_workspace)
    path = proof_workspace / record
    data = json.loads(path.read_text())
    (evidence,) = (
        item["annotations"]
        for item in data["predicate"]["configuration"]
        if item["name"] == "llm-preflight/evidence"
    )
    evidence["checkedAt"] = checked_at
    path.write_text(json.dumps(data))

    result = _tool(proof_workspace, "verify", {"record": record})["result"]

    assert result["isError"] is False
    assert result["structuredContent"]["integrity"]["problems"]
    assert result["structuredContent"]["freshness"]["state"] == "unknown"


@pytest.mark.parametrize("meta", [None, META], ids=["standard", "2026"])
def test_gate_returns_the_cli_json_and_first_text_line(
    proof_workspace, monkeypatch, capsys, meta
):
    flags = ("--prompt", "json", "--max-age-days", "10")
    config = proof_workspace / "benchmark.json"
    records = proof_workspace / "results"
    _, cli_json = _cli(
        monkeypatch,
        capsys,
        "gate",
        config,
        "--repository",
        "acme/app",
        "--records",
        records,
        *flags,
        "--json",
    )
    _, cli_text = _cli(
        monkeypatch,
        capsys,
        "gate",
        config,
        "--repository",
        "acme/app",
        "--records",
        records,
        *flags,
    )

    result = _tool(
        proof_workspace,
        "gate",
        {
            "repository": "acme/app",
            "records": ["results"],
            "prompt": "json",
            "max_age_days": 10,
        },
        meta,
    )["result"]

    content = result["structuredContent"]
    assert result["isError"] is False
    assert content == json.loads(cli_json)
    assert content["decision"] == "blocked"
    assert content["reason_code"] == "inconclusive_record"
    assert content["selection"]["prompt"] == "json"
    assert result["content"][0]["text"] == cli_text.splitlines()[0]
    assert result["content"][0]["text"].startswith("Gate: blocked")
    assert ("resultType" in result) is (meta is not None)


def test_gate_blocks_a_prompt_record_whose_run_sent_the_profiles(
    tmp_path, monkeypatch, capsys
):
    for name in PROOF_GITHUB:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    prompts = [*PROOF_CONFIG["prompts"], {"name": "other", "prompt": "Reply."}]
    config = {**PROOF_CONFIG, "prompts": prompts, "profiles": ["other"]}
    (tmp_path / "benchmark.json").write_text(json.dumps(config))
    current = run_command.select_custom_prompt
    with monkeypatch.context() as earlier:
        # Earlier versions kept `profiles`, so the run sent them instead.
        earlier.setattr(
            run_command,
            "select_custom_prompt",
            lambda loaded, name: {
                **current(loaded, name),
                "profiles": loaded["profiles"],
            },
        )
        for name, value in PROOF_GITHUB.items():
            earlier.setenv(name, value)
        run = ("benchmark.json", "--prompt", "json", "--output-dir", "results")
        _cli(earlier, capsys, *run)
        (result,) = (tmp_path / "results").glob("*.json")
        assert _cli(earlier, capsys, "attest", result)[0] == 0

    content = _tool(
        tmp_path,
        "gate",
        {"repository": "acme/app", "records": ["results"], "prompt": "json"},
    )["result"]["structuredContent"]

    assert (content["decision"], content["reason_code"]) == (
        "blocked",
        "contract_changed",
    )


def test_gate_requires_the_selection_the_agent_names(proof_workspace):
    content = _tool(
        proof_workspace, "gate", {"repository": "acme/app", "records": ["results"]}
    )["result"]["structuredContent"]

    assert content["reason_code"] == "selection_changed"
    assert "this gate requires a default run" in content["why"]


@pytest.mark.parametrize("argument", ["prompt", "environment"])
def test_gate_refuses_an_empty_prompt_or_environment(proof_workspace, argument):
    result = _tool(
        proof_workspace,
        "gate",
        {"repository": "acme/app", "records": ["results"], argument: ""},
    )["result"]

    assert result["isError"] is True
    content = result["structuredContent"]
    assert content["error"] == f"{argument} must be a non-empty string"
    assert "decision" not in content


def test_gate_defaults_to_the_workspace_benchmark_json(proof_workspace):
    content = _tool(
        proof_workspace, "gate", {"repository": "acme/app", "records": ["results"]}
    )["result"]["structuredContent"]

    assert content["config"] == str(proof_workspace / "benchmark.json")


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("verify", {"record": "../outside.preflight.json"}),
        ("verify", {"record": "/etc/hostname"}),
        ("verify", {"record": "linked/outside.preflight.json"}),
        ("gate", {"records": ["../outside"]}),
        ("gate", {"records": ["results", "/tmp"]}),
        ("gate", {"records": ["linked"]}),
        ("gate", {"config": "../benchmark.json", "records": ["results"]}),
    ],
)
def test_proof_tools_never_read_paths_outside_the_workspace(
    tmp_path, monkeypatch, name, arguments
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.preflight.json").write_text('{"secret": "gpt-gone"}')
    (workspace / "linked").symlink_to(outside, target_is_directory=True)
    (workspace / "results").mkdir()

    response = _tool(workspace, name, arguments)

    result = response["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["error"] in {
        "path must stay within the MCP workspace",
        "paths must be relative to the MCP workspace",
    }
    assert "gpt-gone" not in json.dumps(response)


def test_gate_refuses_a_record_file_linked_from_outside_the_workspace(
    proof_workspace, tmp_path_factory
):
    outside = tmp_path_factory.mktemp("outside") / "stolen.preflight.json"
    outside.write_text('{"secret": "gpt-gone"}')
    (proof_workspace / "results" / "linked.preflight.json").symlink_to(outside)

    response = _tool(
        proof_workspace, "gate", {"repository": "acme/app", "records": ["results"]}
    )

    content = response["result"]["structuredContent"]
    assert content["decision"] == "undecided"
    assert content["reason_code"] == "record_error"
    assert "resolves outside the MCP workspace" in content["why"]
    assert "gpt-gone" not in json.dumps(response)


def test_verify_never_hashes_a_subject_linked_from_outside_the_workspace(
    proof_workspace, tmp_path_factory
):
    record = _record_name(proof_workspace)
    subject = json.loads((proof_workspace / record).read_text())["subject"][0]["name"]
    outside = tmp_path_factory.mktemp("outside") / "benchmark.json"
    outside.write_text(json.dumps(PROOF_CONFIG))
    (proof_workspace / subject).unlink()
    (proof_workspace / subject).symlink_to(outside)

    content = _tool(proof_workspace, "verify", {"record": record})["result"][
        "structuredContent"
    ]

    assert content["integrity"]["subjects"][0]["state"] == "absent"


def test_proof_tools_open_no_network_connection(proof_workspace, monkeypatch):
    import socket

    def refuse(*args, **kwargs):
        raise AssertionError("a proof tool opened a network connection")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)

    verify = _tool(proof_workspace, "verify", {"record": _record_name(proof_workspace)})
    gate = _tool(
        proof_workspace,
        "gate",
        {"repository": "acme/app", "records": ["results"], "prompt": "json"},
    )

    assert verify["result"]["isError"] is False
    assert gate["result"]["structuredContent"]["network_accessed"] is False


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("verify", {}),
        ("verify", {"record": ""}),
        ("verify", {"record": "a", "max_age_days": 0}),
        ("verify", {"record": "a", "max_age_days": 3651}),
        ("verify", {"record": "a", "max_age_days": True}),
        ("verify", {"record": "a", "max_age_days": "30"}),
        ("verify", {"record": "a", "json": True}),
        ("gate", {}),
        ("gate", {"records": []}),
        ("gate", {"records": "results"}),
        ("gate", {"records": [""]}),
        ("gate", {"records": [7]}),
        (
            "gate",
            {
                "repository": "acme/app",
                "records": ["results"],
                "migration_check": "yes",
            },
        ),
        ("gate", {"repository": "acme/app", "records": ["results"], "prompt": ""}),
        ("gate", {"repository": "acme/app", "records": ["results"], "smoke": 1}),
        (
            "gate",
            {"repository": "acme/app", "records": ["results"], "profiles": "json"},
        ),
    ],
)
def test_proof_tools_reject_arguments_outside_their_schema(tmp_path, name, arguments):
    _assert_refused_arguments(_tool(tmp_path, name, arguments), name, arguments)


@pytest.mark.parametrize(
    "arguments",
    [
        {
            "repository": "acme/app",
            "records": ["results"],
            "prompt": "json",
            "tests": "json",
        },
        {
            "repository": "acme/app",
            "records": ["results"],
            "migration_check": True,
            "tests": "json",
        },
        {
            "repository": "acme/app",
            "records": ["results"],
            "migration_check": True,
            "prompt": "json",
        },
    ],
)
def test_gate_refuses_the_selections_a_run_refuses(proof_workspace, arguments):
    result = _tool(proof_workspace, "gate", arguments)["result"]

    assert result["isError"] is True
    assert "cannot be combined" in result["structuredContent"]["error"]


@pytest.mark.parametrize(
    ("selection", "error"),
    [
        ({"tests": " "}, "tests needs at least one test name"),
        ({"tests": ","}, "tests needs at least one test name"),
        ({"tests": ",", "prompt": "json"}, "tests needs at least one test name"),
        # The input schema refuses an empty string before the gate runs.
        ({"tests": ""}, "tests must be a non-empty string"),
    ],
)
def test_gate_refuses_a_tests_value_that_names_no_test(
    proof_workspace, selection, error
):
    arguments = {"repository": "acme/app", "records": ["results"], **selection}

    result = _tool(proof_workspace, "gate", arguments)["result"]

    assert result["isError"] is True
    assert result["structuredContent"]["error"] == error
    assert "decision" not in result["structuredContent"]


def test_proof_tools_are_read_only_idempotent_and_closed_world(tmp_path):
    listed = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, tmp_path
    )
    by_name = {tool["name"]: tool for tool in listed["result"]["tools"]}

    for name in ("verify", "gate"):
        assert by_name[name]["annotations"] == by_name["audit_source"]["annotations"]
        assert "not approval" in by_name[name]["description"]
    assert by_name["verify"]["inputSchema"]["required"] == ["record"]
    assert by_name["gate"]["inputSchema"]["required"] == ["records"]


def test_agent_guidance_never_presents_a_gate_pass_as_approval(tmp_path):
    root = Path(__file__).parent.parent
    skill = (root / "plugins/llm-preflight/skills/llm-preflight/SKILL.md").read_text()
    guide = (root / "docs/automation/mcp.md").read_text()
    readme = (root / "README.md").read_text()
    instructions = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, tmp_path
    )["result"]["instructions"]

    for text in (mcp.SAFE_WORKFLOW, skill, guide, instructions):
        flat = " ".join(text.split()).casefold()
        assert "a gate `pass` is not approval" in flat
    assert "| `verify` |" in guide
    assert "| `gate` |" in guide
    assert "nine tools" in " ".join(guide.split())
    assert "nine tools" in " ".join(readme.split())


def test_agent_guidance_names_the_unread_causes_of_an_inconclusive_audit():
    root = Path(__file__).parent.parent
    skill = (root / "plugins/llm-preflight/skills/llm-preflight/SKILL.md").read_text()
    guide = (root / "docs/automation/mcp.md").read_text()
    schema = next(
        tool["outputSchema"]["description"]
        for tool in mcp_schema.tools()
        if tool["name"] == "audit_source"
    )

    for text in (mcp.SAFE_WORKFLOW, skill, guide, schema):
        flat = " ".join(text.split())
        assert "a selected file could not be read" in flat
        assert "no file was read" in flat
        assert "a folder could not be listed" in flat
    for page in ("reference/results.md", "automation/coding-agents.md"):
        flat = " ".join((root / "docs" / page).read_text().split())
        assert "a folder could not be listed" in flat, page


def test_agent_guidance_asks_for_the_audit_coverage_counts(tmp_path):
    root = Path(__file__).parent.parent
    skill = (root / "plugins/llm-preflight/skills/llm-preflight/SKILL.md").read_text()
    instructions = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, tmp_path
    )["result"]["instructions"]

    guide = (root / "docs/automation/mcp.md").read_text()

    for text in (mcp.SAFE_WORKFLOW, skill, instructions, guide):
        flat = " ".join(text.split())
        for count in (
            "`coverage.unknown`",
            "`runtime_built`",
            "`skipped`",
            "`model: null`",
        ):
            assert count in flat


def test_gate_without_a_repository_cannot_decide(proof_workspace):
    result = _tool(proof_workspace, "gate", {"records": ["results"]})["result"]

    assert result["isError"] is False
    assert result["structuredContent"]["reason_code"] == "repository_unknown"
    assert result["content"][0]["text"].startswith("Gate: cannot decide")


@pytest.mark.parametrize("repository", ["", "acme", "acme/app/x", "acme/app\n"])
def test_gate_rejects_a_malformed_repository(proof_workspace, repository):
    response = _tool(
        proof_workspace, "gate", {"repository": repository, "records": ["results"]}
    )

    if "error" in response:
        assert response["error"]["code"] == -32602
    else:
        assert response["result"]["isError"] is True
        expected = "OWNER/NAME" if repository else "repository must be"
        assert expected in response["result"]["structuredContent"]["error"]


def _strict_utf8(response):
    """A JSON-RPC message as an SDK reads it: strict UTF-8, no lone surrogate."""
    return json.dumps(response, ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize(
    "edit",
    [
        lambda record: record["predicate"].update(url="X\udcffY"),
        lambda record: next(
            item["annotations"]["ci"]
            for item in record["predicate"]["configuration"]
            if item["name"] == "llm-preflight/evidence"
        ).update(repository="acme/a\udcff", serverUrl="https://\ud800"),
        lambda record: next(
            item["annotations"]["routes"][0]
            for item in record["predicate"]["configuration"]
            if item["name"] == "llm-preflight/routes"
        ).update(provider="mo\udcffck", model="lo\ud800cal"),
    ],
    ids=["url", "repository", "route"],
)
def test_proof_tools_answer_in_strict_utf8_for_record_strings_that_are_not_text(
    proof_workspace, edit
):
    path = proof_workspace / _record_name(proof_workspace)
    record = json.loads(path.read_text())
    edit(record)
    path.write_text(json.dumps(record))

    verify = _tool(proof_workspace, "verify", {"record": _record_name(proof_workspace)})
    gate = _tool(
        proof_workspace,
        "gate",
        {"repository": "acme/app", "records": ["results"], "prompt": "json"},
    )

    for response in (verify, gate):
        assert response["result"]["isError"] is False
        _strict_utf8(response)
    assert verify["result"]["structuredContent"]["integrity"]["ok"] is False
    assert gate["result"]["structuredContent"]["reason_code"] == "inconsistent_record"


def test_gate_tool_takes_the_smoke_selection(proof_workspace):
    content = _tool(
        proof_workspace,
        "gate",
        {
            "repository": "acme/app",
            "records": ["results"],
            "prompt": "json",
            "smoke": True,
        },
    )["result"]["structuredContent"]

    assert content["reason_code"] == "selection_changed"
    assert content["selection"]["smoke"] is True
    assert "this gate requires --smoke --prompt json" in content["why"]


def test_gate_tool_refuses_a_repository_that_contradicts_github_repository(
    proof_workspace, monkeypatch
):
    monkeypatch.setenv("GITHUB_REPOSITORY", "fork/app")

    result = _tool(
        proof_workspace,
        "gate",
        {"repository": "acme/app", "records": ["results"], "prompt": "json"},
    )["result"]

    assert result["isError"] is False
    assert result["structuredContent"]["reason_code"] == "repository_unknown"
    assert "GITHUB_REPOSITORY is fork/app" in result["structuredContent"]["why"]


def test_dry_run_plan_tool_never_returns_a_url_token(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [
                    {
                        "provider": "openai_compatible",
                        "model": "router",
                        "base_url": "https://proxy.example/SENTINELPATH"
                        "?key=SENTINELQUERY",
                    }
                ],
            }
        )
    )

    result = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )["result"]

    assert "SENTINEL" not in json.dumps(result)
    model = result["structuredContent"]["models"][0]
    assert model["base_url"] == "https://proxy.example/[REDACTED]"


def _migrate_rows(monkeypatch):
    row = {"as_of": "2026-11-01", "source_url": "https://example.test/deprecations"}
    monkeypatch.setattr(
        retirements,
        "PUBLIC_RETIREMENTS",
        {
            ("openai", "old"): {
                **row,
                "status": "retired",
                "replacement": "new",
                "retirement_date": "2026-10-01",
            },
            ("openai", "new"): {**row, "status": "active"},
        },
    )
    monkeypatch.setattr(clock, "today_utc", lambda: date(2026, 11, 5))


def _migrate_call(tmp_path, arguments):
    return mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "migrate_plan", "arguments": arguments},
        },
        tmp_path,
    )["result"]


def test_migrate_plan_tool_is_read_only_and_matches_cli(tmp_path, monkeypatch, capsys):
    from llm_preflight import cli

    _migrate_rows(monkeypatch)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 11, 5))
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "name": "bench",
                "prompt": "hi",
                "models": [{"provider": "openai", "model": "old"}],
            }
        )
    )
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "migrate", str(config), "--source", str(tmp_path), "--json"],
    )
    cli.main()
    cli_report = json.loads(capsys.readouterr().out)

    def refuse(*args, **kwargs):
        raise AssertionError("migrate_plan must not run, load env or open a socket")

    monkeypatch.setattr(runner, "run_benchmark", refuse)
    monkeypatch.setattr(env, "env_entries", refuse)
    monkeypatch.setattr("socket.socket.connect", refuse)
    result = _migrate_call(tmp_path, {"config": "benchmark.json"})

    assert result["isError"] is False
    assert result["structuredContent"] == cli_report
    report = result["structuredContent"]
    assert result["content"][0]["text"].startswith("Decision: fail. Oldest bundled ")
    assert report["smoke"] is None
    assert report["approval"] == {"state": "missing"}
    assert report["paid_requests_made"] == 0
    assert report["candidate_config"]["path"] is None
    assert report["candidate_config"]["config"]["models"][0]["model"] == "new"
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_migrate_plan_redacts_secret_like_values_in_the_candidate(
    tmp_path, monkeypatch
):
    _migrate_rows(monkeypatch)
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "name": "bench",
                "prompt": "hi",
                "_api_key": "sk-abcdefghijklmnopqrstuvwxyz123456",
                "models": [{"provider": "openai", "model": "old"}],
            }
        )
    )
    result = _migrate_call(tmp_path, {"config": "benchmark.json"})

    assert result["isError"] is False
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in json.dumps(result)
    candidate = result["structuredContent"]["candidate_config"]["config"]
    assert candidate["_api_key"] == "[REDACTED]"


def test_migrate_plan_rejects_discovery_and_bad_arguments(tmp_path, monkeypatch):
    _migrate_rows(monkeypatch)
    (tmp_path / "discovery.json").write_text(
        json.dumps(
            {
                "name": "d",
                "prompt": "hi",
                "discovery": {"provider": "openai"},
                "models": [{"provider": "openai", "model": "old"}],
            }
        )
    )
    result = _migrate_call(tmp_path, {"config": "discovery.json"})
    assert result["isError"] is True
    assert "discovery" in result["structuredContent"]["error"]
    for arguments in ({}, {"config": "x.json", "output": "y.json"}):
        response = mcp._response(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "migrate_plan", "arguments": arguments},
            },
            tmp_path,
        )
        assert response["result"]["isError"] is True
        assert "argument: " in response["result"]["structuredContent"]["error"]


def test_migrate_plan_declares_a_read_only_closed_world_schema(tmp_path):
    listed = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, tmp_path
    )
    tool = {t["name"]: t for t in listed["result"]["tools"]}["migrate_plan"]

    assert tool["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "openWorldHint": False,
    }
    assert tool["inputSchema"] == {
        "type": "object",
        "properties": {
            "config": {
                "type": "string",
                "minLength": 1,
                "description": "Workspace-relative benchmark config file.",
            }
        },
        "required": ["config"],
        "additionalProperties": False,
    }


def test_migrate_plan_output_schema_pins_decision_and_missing_approval(tmp_path):
    schema = {t["name"]: t for t in mcp_schema.tools()}["migrate_plan"]["outputSchema"]
    properties = schema["properties"]

    assert properties["decision"] == {"enum": ["fail", "inconclusive", "pass", "none"]}
    assert properties["approval"] == {"type": "object"}


def test_migrate_docs_describe_the_read_only_mcp_tool():
    root = Path(__file__).parent.parent
    guide = " ".join((root / "docs/guides/retirements.md").read_text().split())
    decisions = " ".join((root / "docs/DECISIONS.md").read_text().split())
    mcp_doc = " ".join((root / "docs/automation/mcp.md").read_text().split())

    assert "It has no MCP tool" not in guide
    assert "`migrate_plan`" in guide
    assert "do not expose it as an MCP tool" not in decisions
    assert "`migrate_plan`" in decisions
    assert "save `candidate_config.config`" in mcp_doc


def test_migrate_plan_follow_up_is_stated_in_band(tmp_path):
    initialized = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, tmp_path
    )
    listed = mcp._response(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, tmp_path
    )
    description = {t["name"]: t for t in listed["result"]["tools"]}["migrate_plan"][
        "description"
    ]
    texts = (
        description,
        mcp.SAFE_WORKFLOW,
        initialized["result"]["instructions"],
    )

    for text in texts:
        flat = " ".join(text.split())
        assert "save `candidate_config.config` beside the source config" in flat
        assert "`output` is not an accepted argument" in flat
        assert "`next_steps` uses CLI wording" in flat
        assert "`confirm_paid_run`" in flat


def test_decision_and_docs_without_main_branch_notes():
    root = Path(__file__).parent.parent
    flat = {
        name: " ".join((root / name).read_text().split())
        for name in ("docs/automation/mcp.md", "README.md", "docs/DECISIONS.md")
    }

    assert "not in 2.23.1" not in flat["docs/automation/mcp.md"]
    assert "not in 2.23.1" not in flat["README.md"]
    assert (
        "`migrate --run` is command-line only and has no MCP tool"
        in flat["docs/DECISIONS.md"]
    )
    assert "behind an approval receipt" not in flat["docs/DECISIONS.md"]


@pytest.mark.parametrize("tool", ["validate_config", "dry_run_plan", "run_preflight"])
@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"profiles": [{"a": 1}]}, "'profiles' must be a string or a list of strings"),
        ({"models": 5}, "'models' must be a list, got int"),
        ({"prompt": 5}, "'prompt' must be a string, got int"),
    ],
    ids=["profiles", "models", "prompt"],
)
def test_mcp_malformed_config_shape_is_an_error_naming_the_field(
    tmp_path, tool, override, message
):
    config = {
        "prompt": "hi",
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
        **override,
    }
    (tmp_path / "benchmark.json").write_text(json.dumps(config))
    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": {"config": "benchmark.json"}},
        },
        tmp_path,
    )
    result = response["result"]
    assert result["isError"] is True
    text = json.dumps(result)
    assert message in text
    assert "has no attribute" not in text


VALID_UNTIL_STEP = (
    "Report `retirements.snapshot.valid_until` with it: after that day the "
    "selected models' snapshot rows are stale and the decision turns "
    "`inconclusive`; it is absent when no selected model has a non-retired row."
)
VALID_UNTIL_AUDIT = (
    "`retirement_snapshot.valid_until`, the last day before the oldest "
    "bundled row turns stale"
)


def test_agent_guidance_reports_snapshot_valid_until(tmp_path):
    root = Path(__file__).parent.parent
    skill = (root / "plugins/llm-preflight/skills/llm-preflight/SKILL.md").read_text()
    guide = (root / "docs/automation/mcp.md").read_text()
    instructions = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, tmp_path
    )["result"]["instructions"]

    for text in (mcp.SAFE_WORKFLOW, skill, guide):
        flat = " ".join(text.split())
        assert VALID_UNTIL_STEP in flat
        assert VALID_UNTIL_AUDIT in flat
    flat = " ".join(instructions.split())
    assert "`retirements.snapshot.valid_until`" in flat
    assert "`retirement_snapshot.valid_until`" in flat
    for page in ("coding-agents.md",):
        flat = " ".join((root / "docs/automation" / page).read_text().split())
        assert "`retirement.snapshot.valid_until`" in flat
        assert "`retirements.snapshot.valid_until`" in flat


def test_cli_agent_guides_name_alias_unmapped_and_limit_breach():
    root = Path(__file__).parent.parent
    for page in ("coding-agents.md",):
        flat = " ".join((root / "docs/automation" / page).read_text().split())
        assert "`alias_unmapped`" in flat
        assert (
            "a dry run that breaks a limit exits 2; report "
            "`budget_limits.violations`" in flat
        )


def test_valid_until_is_defined_as_the_last_valid_day_everywhere(tmp_path):
    root = Path(__file__).parent.parent
    instructions = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, tmp_path
    )["result"]["instructions"]
    texts = {
        "safe-workflow": mcp.SAFE_WORKFLOW,
        "initialize": instructions,
        "skill": (
            root / "plugins/llm-preflight/skills/llm-preflight/SKILL.md"
        ).read_text(),
        "mcp.md": (root / "docs/automation/mcp.md").read_text(),
        "coding-agents.md": (root / "docs/automation/coding-agents.md").read_text(),
    }
    for name, text in texts.items():
        flat = " ".join(text.split())
        assert "the day the selected rows turn stale" not in flat, name
        assert "valid_until" in flat, name
    for name in ("initialize", "coding-agents.md"):
        flat = " ".join(texts[name].split())
        assert "the last day the selected rows are valid" in flat, name
    flat = " ".join(texts["initialize"].split())
    assert (
        "`inconclusive` for a retiring model or a stale snapshot row, or an "
        "`alias_unmapped`" in flat
    )


def test_dry_run_plan_tool_reports_ignored_owner_price(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [
                    {
                        "provider": "openai",
                        "model": "gpt-4.1",
                        "cached_input_cost_per_million": 0.9,
                    }
                ],
            }
        )
    )
    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )
    warnings = response["result"]["structuredContent"]["pricing_warnings"]
    assert [w["code"] for w in warnings if w["code"] == "owner_price_ignored"] == [
        "owner_price_ignored"
    ]


def test_dry_run_plan_tool_refuses_an_unrated_bedrock_gpt_under_a_cost_limit(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 12, 28))
    model = "us.openai.gpt-6-sol"
    route = "https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1"
    overlay = tmp_path / ".llm-preflight" / "models.json"
    overlay.parent.mkdir()
    price = {
        "input_cost_per_million": 7.0,
        "output_cost_per_million": 9.0,
        "as_of": "2026-12-20",
        "source_url": "https://example.com/pricing",
    }
    overlay.write_text(
        json.dumps({"schema_version": 1, "prices": {"bedrock": {model: price}}})
    )
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "max_estimated_cost_usd": 1,
                "models": [{"provider": "bedrock", "model": model, "base_url": route}],
            }
        )
    )

    response = _tool(tmp_path, "dry_run_plan", {"config": "benchmark.json"})

    content = response["result"]["structuredContent"]
    assert content["ok"] is False
    assert "a cache write the model makes" in json.dumps(content)


def test_run_tool_agent_smoke_on_mistral_large_4_with_top_p_one(tmp_path, monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "profiles": "agent-smoke",
                "models": [{"provider": "mistral", "model": "mistral-large-4"}],
                "request": {
                    "temperature": 0,
                    "max_output_tokens": 128,
                    "provider_options": {"mistral": {"top_p": 1}},
                },
            }
        )
    )
    plan = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )
    assert plan["result"]["isError"] is False
    assert plan["result"]["structuredContent"]["ok"] is True


GEO = {"provider_options": {"anthropic": {"inference_geo": "us"}}}


def _geo_config(tmp_path, models, **extra):
    config = {"prompt": "hi", "models": models, **extra}
    (tmp_path / "benchmark.json").write_text(json.dumps(config))
    return tmp_path / "benchmark.json"


@pytest.mark.parametrize(
    "model", ["claude-opus-4-5-20251101", "claude-haiku-4-5-20251001"]
)
def test_validate_config_matches_doctor_for_models_without_inference_geo(
    tmp_path, monkeypatch, capsys, model
):

    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 10, 9))
    config = _geo_config(
        tmp_path, [{"provider": "anthropic", "model": model}], request=GEO
    )
    message = f"{model} does not support inference_geo"

    code, out = _cli(monkeypatch, capsys, config, "--doctor", "--json", "--no-env-file")

    assert code == 1
    assert message in [check.get("message") for check in json.loads(out)["checks"]]
    content = _validate(tmp_path)
    assert content["ok"] is False
    assert content["checks"] == [{"ok": False, "model": model, "message": message}]


def test_validate_config_checks_profile_request_options(tmp_path):
    _geo_config(
        tmp_path,
        [{"provider": "anthropic", "model": "claude-opus-4-5-20251101"}],
        profiles="geo",
        prompts=[{"name": "geo", "prompt": "hi", "request": GEO}],
    )

    assert _validate(tmp_path)["ok"] is False


def test_validate_config_lists_each_failing_model_once(tmp_path):
    _geo_config(
        tmp_path,
        [
            {"provider": "anthropic", "model": "claude-opus-4-5-20251101"},
            {"provider": "anthropic", "model": "claude-opus-4-8"},
            {"provider": "mock", "model": "claude-opus-4-5-20251101"},
        ],
        request=GEO,
    )

    content = _validate(tmp_path)
    assert content["ok"] is False
    assert [check["model"] for check in content["checks"]] == [
        "claude-opus-4-5-20251101"
    ]


def test_validate_config_valid_config_reports_empty_checks(tmp_path):
    _geo_config(tmp_path, [{"provider": "mock", "model": "local", "response": "ok"}])

    assert _validate(tmp_path) == {"ok": True, "name": None, "models": 1, "checks": []}


_DRAFT_FIXTURES = Path(__file__).parent / "fixtures" / "contract_draft"


def _draft_call(tmp_path, arguments):
    return mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "draft_contract", "arguments": arguments},
        },
        tmp_path,
    )


def test_draft_contract_tool_readonly_writes_nothing(tmp_path, monkeypatch):
    import shutil

    shutil.copytree(_DRAFT_FIXTURES / "pydantic_app", tmp_path / "app")
    before = sorted(str(p) for p in tmp_path.rglob("*"))

    def refuse(*args, **kwargs):
        raise AssertionError("draft_contract must not run, load env or open a socket")

    monkeypatch.setattr(runner, "run_benchmark", refuse)
    monkeypatch.setattr(env, "env_entries", refuse)
    monkeypatch.setattr("socket.socket.connect", refuse)
    result = _draft_call(tmp_path, {"path": "app"})["result"]

    report = result["structuredContent"]
    assert result["isError"] is False
    assert report["ok"] is True
    assert report["written"] is None
    assert report["config"]["prompts"][0]["name"] == "ticket"
    assert report["review_required"] is True
    assert result["content"][0]["text"].startswith("Target: Ticket")
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before


def test_draft_contract_takes_a_schema_target_and_responses(tmp_path):
    (tmp_path / "schema.json").write_text(
        '{"type": "object", "required": ["a"], "properties": '
        '{"a": {"type": "string", "pattern": "x"}}}'
    )
    (tmp_path / "recorded").mkdir()
    (tmp_path / "recorded" / "r.json").write_text('{"a": "v"}')
    (tmp_path / "recorded" / "bad.json").write_text('{"a": 1}')

    result = _draft_call(
        tmp_path,
        {"path": ".", "target": "schema.json", "responses": "recorded"},
    )["result"]

    report = result["structuredContent"]
    assert result["isError"] is False
    assert report["target"]["kind"] == "json_schema"
    assert [i["construct"] for i in report["not_inferred"]] == ["pattern"]
    assert [f["origin"] for f in report["fixtures"] if f["expect"] == "pass"] == [
        "responses"
    ]
    assert [c["source"] for c in report["conflicts"]] == ["bad.json:1"]
    assert report["written"] is None
    assert report["next_commands"] == []


def test_draft_contract_responses_are_confined_to_the_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "schema.json").write_text(
        '{"type": "object", "properties": {"a": {"type": "string"}}}'
    )
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "r.json").write_text('{"a": "v"}')
    (workspace / "link").symlink_to(tmp_path / "outside")

    for responses in ("..", "../outside", str(tmp_path / "outside"), "link"):
        result = _draft_call(
            workspace,
            {"path": ".", "target": "schema.json", "responses": responses},
        )["result"]
        assert result["isError"] is True, responses
        assert "workspace" in result["structuredContent"]["error"]


def test_draft_contract_keeps_a_property_named_password(tmp_path):
    (tmp_path / "schema.json").write_text(
        '{"type": "object", "required": ["password", "token"], "properties": '
        '{"password": {"type": "string"}, "token": {"type": "string"}}}'
    )
    (tmp_path / "app.py").write_text(
        "from dataclasses import dataclass\n\n@dataclass\nclass Login:\n"
        "    password: str\n    secret: str\n"
    )

    for target in ("schema.json", "app.py:Login"):
        result = _draft_call(tmp_path, {"path": ".", "target": target})["result"]

        report = result["structuredContent"]
        assert result["isError"] is False, target
        assert report["ok"] is True
        properties = report["config"]["prompts"][0]["validation"]["json_schema"][
            "properties"
        ]
        assert "password" in properties
        assert "[REDACTED]" not in json.dumps(report)
        assert any(rule["path"] == "$.password" for rule in report["rules"])


def test_draft_contract_refuses_a_draft_that_holds_a_secret_value(tmp_path):
    leaked = "sk-ant-api03-" + "a" * 40  # pragma: allowlist secret
    (tmp_path / "schema.json").write_text(
        '{"type": "object", "properties": {"k": {"type": "string", '
        f'"enum": ["{leaked}", "b"]}}}}}}'
    )

    result = _draft_call(tmp_path, {"path": ".", "target": "schema.json"})["result"]

    assert result["isError"] is True
    error = result["structuredContent"]["error"]
    assert "config.prompts[0]" in error
    assert leaked not in json.dumps(result)


def test_draft_contract_path_confined_to_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    for arguments in ({"path": ".."}, {"path": str(tmp_path)}):
        result = _draft_call(workspace, arguments)["result"]
        assert result["isError"] is True
        assert "workspace" in result["structuredContent"]["error"]


def test_draft_contract_rejects_bad_arguments(tmp_path):
    for arguments in (
        {},
        {"path": "a", "extra": "x"},
        {"path": "a", "target": ""},
        {"path": "a", "responses": ""},
        {"path": "a", "responses": 1},
    ):
        response = _draft_call(tmp_path, arguments)
        _assert_refused_arguments(response, "draft_contract", arguments)


def test_draft_contract_declares_a_read_only_closed_world_schema():
    tool = {t["name"]: t for t in mcp_schema.tools()}["draft_contract"]

    assert tool["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "openWorldHint": False,
        "idempotentHint": True,
    }
    assert tool["inputSchema"]["required"] == ["path"]
    assert set(tool["inputSchema"]["properties"]) == {"path", "target", "responses"}
    assert tool["inputSchema"]["additionalProperties"] is False


def test_safe_workflow_names_draft_contract():
    flat = " ".join(mcp.SAFE_WORKFLOW.split())

    assert "`draft_contract`" in flat
    assert "they do not create or approve one" in flat


def test_diff_baseline_tool_refuses_non_result_json(tmp_path):
    (tmp_path / "config.json").write_text("[]")
    (tmp_path / "ok.json").write_text('{"models": []}')

    result = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "diff_baseline",
                "arguments": {"baseline": "config.json", "current": "ok.json"},
            },
        },
        tmp_path,
    )["result"]

    assert result["isError"] is True
    assert "is not a saved result" in result["content"][0]["text"]


def _assert_refused_arguments(response, name, arguments):
    """Every refusal is a tool error; a missing or undeclared argument is named
    with the accepted ones."""
    schema = {t["name"]: t for t in mcp_schema.tools()}[name]["inputSchema"]
    missing = set(schema.get("required", [])) - set(arguments)
    assert response["result"]["isError"] is True
    error = response["result"]["structuredContent"]["error"]
    if missing or set(arguments) - set(schema["properties"]):
        assert f"{name} accepts: " in error
    else:
        assert " must be " in error


@pytest.mark.parametrize(
    ("line", "message"),
    [
        (
            '[{"jsonrpc":"2.0","id":1,"method":"ping"}]',
            "batch requests are not supported",
        ),
        ("[]", "batch requests are not supported"),
        ('"x"', "JSON-RPC message must be an object"),
        ("1", "JSON-RPC message must be an object"),
        ("null", "JSON-RPC message must be an object"),
    ],
)
def test_batch_and_non_object_lines_return_invalid_request(
    tmp_path, monkeypatch, capsys, line, message
):
    responses = _serve(monkeypatch, capsys, tmp_path, [line])

    assert len(responses) == 1
    assert responses[0]["id"] is None
    assert responses[0]["error"] == {"code": -32600, "message": message}


def test_unparseable_line_keeps_parse_error(tmp_path, monkeypatch, capsys):
    responses = _serve(monkeypatch, capsys, tmp_path, ["{not json"])

    assert len(responses) == 1
    assert responses[0]["error"]["code"] == -32700


@pytest.mark.parametrize(
    ("name", "arguments", "relative"),
    [
        ("validate_config", {"config": "missing.json"}, "missing.json"),
        ("validate_config", {"config": "sub/missing.json"}, "sub/missing.json"),
        ("dry_run_plan", {"config": "missing.json"}, "missing.json"),
        ("migrate_plan", {"config": "missing.json"}, "missing.json"),
        ("run_preflight", {"config": "sub/missing.json"}, "sub/missing.json"),
        ("validate_config", {"config": "sub"}, "sub"),
        ("audit_source", {"path": "nope"}, "nope"),
        ("draft_contract", {"path": "nope"}, "nope"),
        ("verify", {"record": "missing.json"}, "missing.json"),
    ],
)
def test_tool_errors_hold_no_absolute_workspace_path(
    tmp_path, name, arguments, relative
):
    workspace = (tmp_path / "wörk space").resolve()
    (workspace / "sub").mkdir(parents=True)

    response = _tool_call(workspace, name, arguments)

    text = json.dumps(response, ensure_ascii=False)
    assert str(workspace) not in text
    assert relative in text


def test_diff_baseline_missing_baseline_holds_no_absolute_path(tmp_path):
    workspace = (tmp_path / "wörk space").resolve()
    workspace.mkdir()
    (workspace / "current.json").write_text("{}")

    response = _tool_call(
        workspace,
        "diff_baseline",
        {"current": "current.json", "baseline": "gone.json"},
    )

    text = json.dumps(response, ensure_ascii=False)
    assert str(workspace) not in text
    assert "gone.json" in text


@pytest.mark.parametrize("path", ["bad.json", "configs/bad.json"])
def test_validate_config_non_json_names_the_file(tmp_path, path):
    (tmp_path / "configs").mkdir()
    (tmp_path / path).write_text("not json")

    for tool in ("validate_config", "dry_run_plan"):
        result = _tool_call(tmp_path, tool, {"config": path})["result"]
        assert result["isError"] is True
        assert result["structuredContent"]["error"] == (
            f"config {path}: not valid JSON: Expecting value (line 1 column 1)"
        )


def test_validate_config_non_utf8_keeps_the_decoder_message(tmp_path):
    (tmp_path / "bad.json").write_bytes(b"\xff\xfe\x00")

    result = _tool_call(tmp_path, "validate_config", {"config": "bad.json"})["result"]

    assert result["isError"] is True
    assert result["structuredContent"]["error"].startswith(
        "config bad.json: not valid JSON: 'utf-8' codec can't decode byte 0xff"
    )


def test_validate_config_bom_keeps_the_decoder_message(tmp_path):
    (tmp_path / "bom.json").write_bytes(b"\xef\xbb\xbf{}")

    result = _tool_call(tmp_path, "validate_config", {"config": "bom.json"})["result"]

    assert result["structuredContent"]["error"] == (
        "config bom.json: not valid JSON: Unexpected UTF-8 BOM "
        "(decode using utf-8-sig) (line 1 column 1)"
    )


def test_prompt_file_decode_error_names_the_prompt_file(tmp_path):
    (tmp_path / "bad.txt").write_bytes(b"\xff\xfe")
    (tmp_path / "c.json").write_text(
        json.dumps(
            {
                "prompts": [
                    {"name": "a", "prompt": "ok"},
                    {"name": "b", "prompt_file": "bad.txt"},
                ],
                "models": [{"provider": "mock", "model": "local", "response": "ok"}],
            }
        )
    )

    result = _tool_call(tmp_path, "validate_config", {"config": "c.json"})["result"]

    assert result["isError"] is True
    error = result["structuredContent"]["error"]
    assert "prompts[1].prompt_file" in error
    assert "not valid JSON" not in error


@pytest.mark.parametrize(
    "text",
    [
        "https://api.example.com/app/v1/chat",
        "/srv/app/config.json",
        "/mnt/app",
    ],
)
def test_relative_text_leaves_text_that_only_contains_the_root(text):
    assert mcp._relative_text(text, Path("/app")) == text


def test_relative_text_edges(tmp_path):
    ws = tmp_path / "ws"
    assert mcp._relative_text(f"x {ws}", ws) == "x ."
    assert mcp._relative_text(f"x {ws}/a/b.json: bad", ws) == "x a/b.json: bad"
    assert mcp._relative_text(f"x {ws}2/a", ws) == f"x {ws}2/a"
    assert mcp._relative_text(f"'{ws}'", ws) == "'.'"


def test_relative_text_matches_the_repr_escaped_root():
    ws = Path("/tmp/back\\slash")
    text = f"[Errno 2] No such file or directory: {str(ws / 'missing.json')!r}"

    assert mcp._relative_text(text, ws) == (
        "[Errno 2] No such file or directory: 'missing.json'"
    )
    assert mcp._relative_text(f"{str(ws)!r}", ws) == "'.'"


def test_relative_text_handles_windows_style_roots():
    from pathlib import PureWindowsPath

    root = "C:\\Users\\me\\ws"
    ws = PureWindowsPath(root)
    text = f"[Errno 2] No such file or directory: {root + chr(92) + 'x.json'!r}"

    assert mcp._relative_text(text, ws) == (
        "[Errno 2] No such file or directory: 'x.json'"
    )
    assert mcp._relative_text(f"{root}\\sub\\x.json", ws) == "sub\\x.json"


@pytest.mark.parametrize("name", ["back\\slash", "tab\tname", "it's here"])
def test_tool_error_hides_a_workspace_whose_repr_differs(tmp_path, name):
    workspace = (tmp_path / name).resolve()
    workspace.mkdir()

    response = _tool_call(workspace, "validate_config", {"config": "missing.json"})

    text = response["result"]["structuredContent"]["error"]
    assert str(workspace) not in text
    assert repr(str(workspace))[1:-1] not in text
    assert "missing.json" in text


@pytest.mark.skipif(os.name == "nt", reason="needs a non-UTF-8 file name")
def test_tool_error_hides_a_non_utf8_workspace(tmp_path):
    workspace = Path(os.fsdecode(os.fsencode(tmp_path) + b"/bad\xff"))
    workspace.mkdir()

    response = _tool_call(workspace, "validate_config", {"config": "missing.json"})

    text = response["result"]["structuredContent"]["error"]
    assert str(workspace) not in text
    assert repr(str(workspace))[1:-1] not in text
    assert "bad" not in text
    assert "missing.json" in text


@pytest.mark.parametrize(
    "name", ["dry_run_plan", "validate_config", "migrate_plan", "run_preflight"]
)
def test_concurrency_zero_is_a_tool_error(monkeypatch, tmp_path, name):
    (tmp_path / "benchmark.json").write_text(
        '{"prompt":"hi","warmups":2,"concurrency":0,'
        '"models":[{"provider":"mock","model":"m","response":"ok"}]}'
    )
    built = []
    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda model, _timeout: built.append(model),
    )
    arguments = {"config": "benchmark.json"}
    if name == "run_preflight":
        arguments["confirm_paid_run"] = True

    result = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        tmp_path,
    )["result"]

    assert result["isError"] is True
    assert (
        "'concurrency' must be an integer of at least 1" in result["content"][0]["text"]
    )
    assert built == []


def test_validate_config_refuses_unsupported_meta_request_options(tmp_path):
    _geo_config(
        tmp_path,
        [{"provider": "meta", "model": "muse-spark-1.3"}],
        request={"provider_options": {"meta": {"stop": ["x"]}}},
    )

    content = _validate(tmp_path)

    assert content["ok"] is False
    assert [check["model"] for check in content["checks"]] == ["muse-spark-1.3"]
    assert "stop" in content["checks"][0]["message"]


@pytest.mark.parametrize(
    "name", ["dry_run_plan", "validate_config", "migrate_plan", "run_preflight"]
)
def test_negative_run_count_is_a_tool_error(monkeypatch, tmp_path, name):
    (tmp_path / "benchmark.json").write_text(
        '{"prompt":"hi","warmups":-1,'
        '"models":[{"provider":"mock","model":"m","response":"ok"}]}'
    )
    built = []
    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda model, _timeout: built.append(model),
    )
    arguments = {"config": "benchmark.json"}
    if name == "run_preflight":
        arguments["confirm_paid_run"] = True

    result = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        tmp_path,
    )["result"]

    assert result["isError"] is True
    assert "'warmups' must be a non-negative integer" in result["content"][0]["text"]
    assert built == []


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (
            {
                "tools": [
                    {
                        "name": "t",
                        "description": "d",
                        "parameters": {
                            "type": "object",
                            "properties": {"a": {"type": ["string", "null"]}},
                        },
                    }
                ]
            },
            "tools[0].parameters.properties.a.type",
        ),
        (
            {
                "validation": {"json_object": True},
                "validation_fixtures": [
                    {"name": "x", "response": "{}", "expect": ["pass"]}
                ],
            },
            "validation_fixtures[0].expect",
        ),
    ],
)
def test_validate_config_names_a_list_valued_contract_field(tmp_path, extra, message):
    config = {
        "prompt": "hi",
        "models": [{"provider": "mock", "model": "m", "response": "{}"}],
        **extra,
    }
    (tmp_path / "benchmark.json").write_text(json.dumps(config))

    result = _tool(tmp_path, "validate_config", {"config": "benchmark.json"})["result"]

    assert result["isError"] is True
    assert message in result["structuredContent"]["error"]


@pytest.mark.parametrize("tool", ["validate_config", "dry_run_plan"])
def test_validate_config_and_dry_run_plan_refuse_duplicate_entry(tmp_path, tool):
    (tmp_path / "c.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [{"provider": "mock", "model": "x", "response": "ok"}] * 2,
            }
        )
    )

    result = _tool_call(tmp_path, tool, {"config": "c.json"})["result"]

    assert result["isError"] is True
    assert (
        "models[0] and models[1] share provider 'mock', model 'x'"
        in (result["structuredContent"]["error"])
    )


_SECRET = "sk-ant-api03-" + "A1b2C3d4E5f6G7h8I9j0"  # pragma: allowlist secret


def _stdio_call(monkeypatch, capsys, workspace, params):
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    return _serve(monkeypatch, capsys, workspace, [json.dumps(request)])


def test_stdio_redacts_a_secret_shaped_tool_name(tmp_path, monkeypatch, capsys):
    responses = _stdio_call(
        monkeypatch, capsys, tmp_path, {"_meta": META, "name": _SECRET, "arguments": {}}
    )

    assert len(responses) == 1
    assert "error" in responses[0]
    assert _SECRET not in json.dumps(responses[0])
    assert "[REDACTED]" in responses[0]["error"]["message"]


def test_stdio_redacts_a_secret_shaped_argument(tmp_path, monkeypatch, capsys):
    responses = _stdio_call(
        monkeypatch,
        capsys,
        tmp_path,
        {"_meta": META, "name": "validate_config", "arguments": {"config": _SECRET}},
    )

    assert len(responses) == 1
    assert _SECRET not in json.dumps(responses[0])
    assert "[REDACTED]" in json.dumps(responses[0])


def test_stdio_draft_contract_keeps_password_and_token_property_names(
    tmp_path, monkeypatch, capsys
):
    (tmp_path / "schema.json").write_text(
        '{"type": "object", "required": ["password", "token"], "properties": '
        '{"password": {"type": "string"}, "token": {"type": "string"}}}'
    )

    responses = _stdio_call(
        monkeypatch,
        capsys,
        tmp_path,
        {
            "_meta": META,
            "name": "draft_contract",
            "arguments": {"path": ".", "target": "schema.json"},
        },
    )

    result = responses[0]["result"]
    structured = result["structuredContent"]
    properties = structured["config"]["prompts"][0]["validation"]["json_schema"][
        "properties"
    ]
    assert properties == {"password": {"type": "string"}, "token": {"type": "string"}}
    assert len(result["content"]) == 1


def test_stdio_rejects_an_unsupported_2026_era_protocol_version(
    tmp_path, monkeypatch, capsys
):
    meta = {"io.modelcontextprotocol/protocolVersion": "2099-01-01"}
    responses = _stdio_call(
        monkeypatch,
        capsys,
        tmp_path,
        {"_meta": meta, "name": "validate_config", "arguments": {}},
    )

    assert len(responses) == 1
    assert responses[0]["error"]["code"] == -32022
    assert responses[0]["error"]["data"] == {"supported": ["2026-07-28"]}


def _paid_gate_call(workspace, config, arguments=None):
    (workspace / "benchmark.json").write_text(json.dumps(config))
    return _tool_call(
        workspace, "run_preflight", {"config": "benchmark.json", **(arguments or {})}
    )["result"]


def _refused_paid_run(result, ran):
    assert ran == []
    assert result["isError"] is True
    assert "confirm_paid_run" in result["content"][0]["text"]


def test_model_without_provider_needs_paid_run_confirmation(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(runner, "run_benchmark", lambda config: ran.append(config))

    result = _paid_gate_call(
        tmp_path, {"prompt": "ok", "models": [{"model": "gpt-test"}]}
    )

    _refused_paid_run(result, ran)


def test_mock_config_with_discovery_needs_paid_run_confirmation(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(runner, "run_benchmark", lambda config: ran.append(config))

    result = _paid_gate_call(
        tmp_path,
        {
            "prompt": "ok",
            "models": [{"provider": "mock", "model": "local", "response": "ok"}],
            "discovery": [{"provider": "openai", "limit": 1}],
        },
    )

    _refused_paid_run(result, ran)


def test_explicit_false_confirmation_never_starts_a_paid_run(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(runner, "run_benchmark", lambda config: ran.append(config))

    result = _paid_gate_call(
        tmp_path,
        {"prompt": "ok", "models": [{"provider": "openai", "model": "gpt-test"}]},
        {"confirm_paid_run": False},
    )

    _refused_paid_run(result, ran)


def test_confirmed_live_run_leaves_no_env_file_key_in_the_process(
    monkeypatch, tmp_path
):
    (tmp_path / ".env.production").write_text("TEST_MCP_SECRET=loaded-for-run\n")
    monkeypatch.delenv("TEST_MCP_SECRET", raising=False)
    seen = []

    def fake_run(config, **kwargs):
        seen.append(redaction.credential_from_env("TEST_MCP_SECRET"))
        return {"ok": True}

    monkeypatch.setattr(runner, "run_benchmark", fake_run)
    monkeypatch.setattr(runner, "save_result", lambda result, out: out / "r.json")

    result = _paid_gate_call(
        tmp_path,
        {"prompt": "ok", "models": [{"provider": "openai", "model": "gpt-test"}]},
        {"confirm_paid_run": True},
    )

    assert result["isError"] is False
    assert seen == ["loaded-for-run"]
    assert "TEST_MCP_SECRET" not in os.environ


def test_unconfirmed_live_and_mock_runs_never_call_load_env_file(monkeypatch, tmp_path):
    loaded = []
    monkeypatch.setattr(env, "env_entries", lambda path: loaded.append(path) or [])
    (tmp_path / ".env.production").write_text("TEST_MCP_SECRET=must-not-load\n")
    live = {"prompt": "ok", "models": [{"provider": "openai", "model": "gpt-test"}]}
    mock = {
        "prompt": "ok",
        "validation": {"exact": "ok"},
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
    }

    assert _paid_gate_call(tmp_path, live)["isError"] is True
    assert _paid_gate_call(tmp_path, mock)["isError"] is False
    assert loaded == []


def test_audit_source_caps_unresolved(tmp_path, audit_snapshot):
    (tmp_path / "c.yaml").write_text("model: ${NAME}\n" * 30)

    content = _audit(tmp_path, {})["result"]["structuredContent"]

    assert len(content["unresolved"]) == 25
    assert content["omitted"]["unresolved"] == 5
    assert content["coverage"]["runtime_built"] == 30


def test_mcp_caps_call_sites_and_reports_omitted(tmp_path, monkeypatch):
    monkeypatch.setattr(clock, "today_utc", lambda: date(2026, 12, 23))
    clean = "client.messages.create(model='claude-sonnet-5-6')\n" * 30
    breaking = "client.messages.create(model='claude-sonnet-5-6', temperature=0)\n"
    (tmp_path / "app.py").write_text(f"import anthropic\n{clean}{breaking}")

    content = _audit(tmp_path, {})["result"]["structuredContent"]
    everything = _audit(tmp_path, {"all": True})["result"]["structuredContent"]

    assert len(content["call_sites"]) == 25
    assert content["call_sites"][0]["result"] == "still_breaks"
    assert content["omitted"]["call_sites"] == 6
    assert content["call_summary"]["found"] == 31
    assert len(everything["call_sites"]) == 31
    assert everything["omitted"]["call_sites"] == 0


def test_served_guidance_reports_the_calls_that_need_more_than_a_new_id(tmp_path):
    root = Path(__file__).parent.parent
    skill = (root / "plugins/llm-preflight/skills/llm-preflight/SKILL.md").read_text()
    instructions = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, tmp_path
    )["result"]["instructions"]

    for text in (mcp.SAFE_WORKFLOW, skill, instructions):
        step = " ".join(text.split())
        assert (
            "Report `call_sites` with a result of `still_breaks` or `needs_review` "
            "too: an SDK call that needs more than the new model ID." in step
        )
        assert "reads only Anthropic Messages calls in Python." in step


@pytest.mark.parametrize("value", ["false", "true", 1, None])
def test_a_non_boolean_paid_run_confirmation_is_refused(monkeypatch, tmp_path, value):
    ran = []
    monkeypatch.setattr(runner, "run_benchmark", lambda config: ran.append(config))
    config = {"prompt": "ok", "models": [{"provider": "openai", "model": "gpt-test"}]}
    (tmp_path / "benchmark.json").write_text(json.dumps(config))

    response = _tool_call(
        tmp_path,
        "run_preflight",
        {"config": "benchmark.json", "confirm_paid_run": value},
    )

    assert response["result"]["isError"] is True
    assert response["result"]["structuredContent"] == {
        "error": "confirm_paid_run must be a boolean"
    }
    assert ran == []


def test_audit_source_keeps_file_order_for_a_mixed_list_at_the_limit(
    tmp_path, audit_snapshot
):
    lines = [f'u{i} = "gpt-mystery-{i}"' for i in range(20)]
    lines += [f'r{i} = "gpt-gone"' for i in range(5)]
    (tmp_path / "app.py").write_text("\n".join(lines) + "\n")

    content = _audit(tmp_path, {})["result"]["structuredContent"]

    assert [item["line"] for item in content["references"]] == list(range(1, 26))
    assert [item["line"] for item in content["findings"]] == list(range(1, 26))


def test_audit_source_capped_result_lists_retired_before_retiring(
    tmp_path, audit_snapshot, monkeypatch
):
    retiring = {
        "status": "deprecated",
        "retirement_date": "2027-01-14",
        "replacement": "gpt-new",
        "as_of": "2026-10-01",
        "source_url": AUDIT_URL,
    }
    monkeypatch.setattr(
        retirements,
        "PUBLIC_RETIREMENTS",
        {**AUDIT_TABLE, ("openai", "gpt-going"): retiring},
    )
    lines = [f'g{i} = "gpt-going"' for i in range(30)]
    lines += [f'r{i} = "gpt-gone"' for i in range(3)]
    (tmp_path / "app.py").write_text("\n".join(lines) + "\n")

    content = _audit(tmp_path, {})["result"]["structuredContent"]

    statuses = [item["retirement"]["status"] for item in content["references"]]
    assert statuses == ["retired"] * 3 + ["retiring"] * 22


def test_gate_with_nested_config_is_undecided(proof_workspace, monkeypatch, capsys):
    config = proof_workspace / "benchmark.json"
    config.write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")

    code, cli_json = _cli(
        monkeypatch,
        capsys,
        "gate",
        config,
        "--repository",
        "acme/app",
        "--records",
        proof_workspace / "results",
        "--json",
    )
    content = _tool(
        proof_workspace, "gate", {"repository": "acme/app", "records": ["results"]}
    )["result"]["structuredContent"]

    assert code == 3
    assert json.loads(cli_json)["decision"] == "undecided"
    assert content["decision"] == "undecided"
    assert "nested too deeply" in content["why"]


def test_tools_list_loads_no_network_module():
    """A fresh server answers the handshake and tool list without the code a
    live run needs."""
    script = (
        "import sys\n"
        "from llm_preflight import mcp\n"
        "mcp.main(['--workspace', '.'])\n"
        "print('\\n'.join(sys.modules), file=sys.stderr)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        input='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
        '{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n',
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=True,
    )
    loaded = set(completed.stderr.split())

    assert '"tools":[' in completed.stdout
    assert not loaded & {"http.client", "socket", "ssl", "urllib.request"}
    assert not loaded & {"llm_preflight.client", "llm_preflight.runner"}


def test_error_reply_keeps_its_id_when_a_late_import_fails(
    monkeypatch, capsys, tmp_path
):
    """An install changed under a running server must still answer the request."""
    from llm_preflight import scan

    monkeypatch.delattr(scan, "files")
    monkeypatch.setitem(sys.modules, "llm_preflight.scan.files", None)
    request = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {
            "name": "diff_baseline",
            "arguments": {"baseline": "missing.json", "current": "missing.json"},
        },
    }

    [reply] = _serve(monkeypatch, capsys, tmp_path, [json.dumps(request)])

    assert reply["id"] == 7
    assert reply["result"]["isError"] is True
    error = reply["result"]["structuredContent"]["error"]
    assert "missing.json" in error
    assert str(tmp_path) not in error


def test_mcp_gate_reports_an_unlistable_records_folder(proof_workspace):
    locked = proof_workspace / "results" / "locked"
    locked.mkdir()
    locked.chmod(0)
    if os.access(locked, os.R_OK):
        locked.chmod(0o700)
        pytest.skip("directory permissions do not block reads here, as for root")
    try:
        response = _tool(
            proof_workspace, "gate", {"repository": "acme/app", "records": ["results"]}
        )
    finally:
        locked.chmod(0o700)

    content = response["result"]["structuredContent"]
    assert (content["decision"], content["reason_code"]) == (
        "undecided",
        "record_error",
    )
    assert "locked cannot be checked" in content["why"]


def test_mcp_gate_reports_a_folder_it_cannot_enter(proof_workspace):
    locked = proof_workspace / "results" / "closed"
    locked.mkdir()
    (locked / "notes.txt").write_text("notes")
    locked.chmod(0o444)
    if os.access(locked, os.X_OK):
        locked.chmod(0o700)
        pytest.skip("directory permissions do not block reads here, as for root")
    try:
        response = _tool(
            proof_workspace, "gate", {"repository": "acme/app", "records": ["results"]}
        )
    finally:
        locked.chmod(0o700)

    content = response["result"]["structuredContent"]
    assert (content["decision"], content["reason_code"]) == (
        "undecided",
        "record_error",
    )
    assert (
        "closed cannot be checked: it can be listed but not entered" in (content["why"])
    )


def test_mcp_dry_run_refuses_a_text_price(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        '{"prompt":"ok","models":[{"provider":"openai_compatible",'
        '"model":"priced-model","base_url":"https://api.example.com/v1","input_cost_per_million":"5",'
        '"output_cost_per_million":5}]}'
    )
    params = {"name": "dry_run_plan", "arguments": {"config": "benchmark.json"}}

    response = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        tmp_path,
    )

    assert response["result"]["isError"] is True
    text = response["result"]["content"][0]["text"]
    assert "input_cost_per_million must be a finite number" in text


def test_mcp_dry_run_names_the_tier_setting(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "max_estimated_cost_usd": 1,
                "request": {"provider_options": {"service_tier": "priority"}},
                "models": [{"provider": "gemini", "model": "gemini-2.5-flash"}],
            }
        )
    )

    result = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )["result"]

    assert "request.provider_options.service_tier" in json.dumps(result)


def test_dry_run_plan_has_no_cost_for_an_unpriced_cache_write(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "request": {
                    "provider_options": {"cache_control": {"type": "ephemeral"}}
                },
                "models": [{"provider": "anthropic", "model": "claude-sonnet-5-5"}],
            }
        )
    )

    result = _tool(tmp_path, "dry_run_plan", {"config": "benchmark.json"})["result"]

    plan = result["structuredContent"]
    assert plan["estimated_cost_usd"] is None
    assert plan["maximum_estimated_cost_usd"] is None


def test_mcp_gate_reports_a_linked_folder_outside_the_workspace(
    proof_workspace, tmp_path_factory
):
    outside = tmp_path_factory.mktemp("outside")
    (outside / "gpt-gone.preflight.json").write_text("{}")
    (proof_workspace / "results" / "latest").symlink_to(outside)

    response = _tool(
        proof_workspace, "gate", {"repository": "acme/app", "records": ["results"]}
    )

    content = response["result"]["structuredContent"]
    assert (content["decision"], content["reason_code"]) == (
        "undecided",
        "record_error",
    )
    assert "latest cannot be checked: it is a link" in content["why"]
    assert "gpt-gone" not in json.dumps(response)
    assert str(outside) not in json.dumps(response)


def test_validate_config_refuses_a_key_beside_provider_sections(tmp_path):
    options = {"all": {"seed": 1}, "top_p": 0.5}
    _geo_config(
        tmp_path,
        [{"provider": "mock", "model": "m"}],
        request={"provider_options": options},
    )

    response = _tool(tmp_path, "validate_config", {"config": "benchmark.json"})

    assert response["result"]["isError"] is True
    assert "request.provider_options.top_p" in response["result"]["content"][0]["text"]


@pytest.mark.usefixtures("snapshot_review_day")
def test_run_preflight_is_inconclusive_without_an_ergo_write_rate(
    monkeypatch, tmp_path
):
    choice = {"delta": {"content": "ok"}, "finish_reason": "stop"}
    usage = {"prompt_tokens": 2000, "completion_tokens": 100}
    body = f"data: {json.dumps({'choices': [choice], 'usage': usage})}\n\n".encode()
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "fake-key")
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url", lambda *_a, **_k: io.BytesIO(body)
    )
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )
    overlay = tmp_path / ".llm-preflight" / "models.json"
    overlay.parent.mkdir()
    row = {
        "input_cost_per_million": 7.0,
        "output_cost_per_million": 9.0,
        "as_of": "2026-12-20",
        "source_url": "https://example.com/models",
    }
    prices = {"bedrock": {"eu.amazon.ergo-1.0": row}}
    overlay.write_text(json.dumps({"schema_version": 1, "prices": prices}))
    model = {
        "provider": "bedrock",
        "model": "eu.amazon.ergo-1.0",
        "base_url": "https://bedrock-runtime.eu-west-1.amazonaws.com/openai/v1",
    }
    config = {"prompt": "hi", "repetitions": 1, "warmups": 0, "models": [model]}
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
    assert coverage["missing_price_requests"] == 1


def test_mcp_dry_run_carries_the_unknown_cost_reason(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "hi",
                "request": {"provider_options": {"service_tier": "flex"}},
                "models": [{"provider": "mock", "model": "m", "response": "ok"}],
            }
        )
    )
    params = {"name": "dry_run_plan", "arguments": {"config": "benchmark.json"}}

    content = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        tmp_path,
    )["result"]["structuredContent"]
    tools = mcp._response({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, tmp_path)

    (tool,) = [t for t in tools["result"]["tools"] if t["name"] == "dry_run_plan"]
    assert content["ok"] is True
    assert content["unknown_cost_reason"] == (
        "the cost is unknown because of request.provider_options.service_tier"
    )
    assert "unknown_cost_reason" in tool["outputSchema"]["properties"]


def test_an_unknown_method_is_answered_with_method_not_found(tmp_path):
    response = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/unknown"}, tmp_path
    )

    assert response["error"] == {"code": -32601, "message": "method not found"}


@pytest.mark.usefixtures("snapshot_review_day")
def test_run_preflight_is_inconclusive_without_a_gpt_write_rate(monkeypatch, tmp_path):
    choice = {"delta": {"content": "ok"}, "finish_reason": "stop"}
    usage = {"prompt_tokens": 2000, "completion_tokens": 100}
    body = f"data: {json.dumps({'choices': [choice], 'usage': usage})}\n\n".encode()
    monkeypatch.setenv("OPENAI_API_KEY", "fake-key")
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url", lambda *_a, **_k: io.BytesIO(body)
    )
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )
    overlay = tmp_path / ".llm-preflight" / "models.json"
    overlay.parent.mkdir()
    row = {
        "input_cost_per_million": 7.0,
        "output_cost_per_million": 9.0,
        "as_of": "2026-12-20",
        "source_url": "https://example.com/models",
    }
    prices = {"openai": {"gpt-6.9-sol": row}}
    overlay.write_text(json.dumps({"schema_version": 1, "prices": prices}))
    model = {
        "provider": "openai",
        "model": "gpt-6.9-sol",
        "adapter": "openai_compatible_chat",
    }
    config = {"prompt": "hi", "repetitions": 1, "warmups": 0, "models": [model]}
    (tmp_path / "benchmark.json").write_text(json.dumps(config))

    result = _tool_call(
        tmp_path,
        "run_preflight",
        {"config": "benchmark.json", "confirm_paid_run": True},
    )["result"]

    assert result["isError"] is False, result["content"]
    content = result["structuredContent"]
    assert content["decision"]["state"] == "inconclusive"
    assert (
        content["models"][0]["summary"]["cost_coverage"]["missing_price_requests"] == 1
    )


def test_run_preflight_is_inconclusive_on_an_older_saved_gpt_price(
    monkeypatch, tmp_path
):
    choice = {"delta": {"content": "ok"}, "finish_reason": "stop"}
    usage = {"prompt_tokens": 2000, "completion_tokens": 100}
    body = f"data: {json.dumps({'choices': [choice], 'usage': usage})}\n\n".encode()
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url", lambda *_a, **_k: io.BytesIO(body)
    )
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )
    model = {
        "provider": "openrouter",
        "model": "openai/gpt-6.2-sol",
        "input_cost_per_million": 2.0,
        "output_cost_per_million": 10.0,
        "pricing_metadata": {"source": "live catalog"},
    }
    config = {"prompt": "hi", "repetitions": 1, "warmups": 0, "models": [model]}
    (tmp_path / "benchmark.json").write_text(json.dumps(config))

    result = _tool_call(
        tmp_path,
        "run_preflight",
        {"config": "benchmark.json", "confirm_paid_run": True},
    )["result"]

    assert result["isError"] is False, result["content"]
    content = result["structuredContent"]
    assert content["decision"]["state"] == "inconclusive"
    assert (
        content["models"][0]["summary"]["cost_coverage"]["missing_price_requests"] == 1
    )


@pytest.mark.parametrize(
    ("selection", "error"),
    [
        (
            {"migration_check": True, "tests": "json"},
            "migration_check cannot be combined with tests or prompt",
        ),
        (
            {"migration_check": True, "prompt": "json"},
            "migration_check cannot be combined with tests or prompt",
        ),
        (
            {"migration_check": True, "tests": "json", "prompt": "json"},
            "migration_check cannot be combined with tests or prompt",
        ),
        (
            {"tests": "json", "prompt": "json"},
            "tests cannot be combined with prompt",
        ),
    ],
)
def test_gate_names_the_excluded_arguments(proof_workspace, selection, error):
    arguments = {"repository": "acme/app", "records": ["results"], **selection}

    result = _tool(proof_workspace, "gate", arguments)["result"]

    assert result["structuredContent"]["error"] == error


def test_dry_run_plan_tool_returns_request_sha256_and_no_system_prompt_text(
    tmp_path, monkeypatch, capsys
):
    config = {
        "prompts": [
            {
                "name": "review",
                "prompt": "Reply with ok.",
                "system_prompt": "SENTINELSYSTEM",
            }
        ],
        "profiles": ["review"],
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
    }
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config))
    code, output = _cli(
        monkeypatch, capsys, path, "--dry-run", "--json", "--no-env-file"
    )[:2]

    content = _tool(tmp_path, "dry_run_plan", {"config": "benchmark.json"})["result"][
        "structuredContent"
    ]

    (row,) = content["test_breakdown"]
    assert re.fullmatch("[0-9a-f]{64}", row["request_sha256"])
    assert "SENTINELSYSTEM" not in json.dumps(content)
    assert code == 0
    assert json.loads(output)["test_breakdown"] == content["test_breakdown"]


def test_dry_run_plan_carries_prompt_digests_without_their_text(tmp_path):
    config = {
        "prompt": "Name the secret fruit.",
        "validation": {"allowed_values": ["persimmon"]},
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
    }
    (tmp_path / "benchmark.json").write_text(json.dumps(config), encoding="utf-8")

    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )

    (row,) = response["result"]["structuredContent"]["test_breakdown"]
    assert len(row["prompt_sha256"]) == len(row["validation_sha256"]) == 64
    text = json.dumps(response)
    assert "secret fruit" not in text and "persimmon" not in text


@pytest.mark.parametrize(
    "settings",
    [
        {"prompt": "Explain the error: 'x-api-key: ' is missing."},
        {"prompt": 'Fix this log line: x-api-key: "abc'},
        {"prompt": "The header line ends with x-api-key: "},
        {"prompt": "hi", "validation": {"contains": "x-api-key:"}},
    ],
)
def test_serialized_json_text_is_not_masked_again(
    settings, tmp_path, monkeypatch, capsys
):
    _migrate_rows(monkeypatch)
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "name": "bench",
                "models": [{"provider": "openai", "model": "old"}],
                **settings,
            }
        )
    )

    result = _stdio_call(
        monkeypatch,
        capsys,
        tmp_path,
        {"name": "migrate_plan", "arguments": {"config": "benchmark.json"}},
    )[0]["result"]

    assert result["isError"] is False
    assert json.loads(result["content"][-1]["text"]) == result["structuredContent"]


def test_serialized_json_text_holds_no_secret(tmp_path, monkeypatch, capsys):
    _migrate_rows(monkeypatch)
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "name": "bench",
                "prompt": 'x-api-key: "synthetic-value" and Bearer abcdefghij0123456789',
                "_api_key": "synthetic-value",  # pragma: allowlist secret
                "models": [{"provider": "openai", "model": "old"}],
            }
        )
    )

    result = _stdio_call(
        monkeypatch,
        capsys,
        tmp_path,
        {"name": "migrate_plan", "arguments": {"config": "benchmark.json"}},
    )[0]["result"]

    text = result["content"][-1]["text"]
    assert "synthetic-value" not in text
    assert "abcdefghij0123456789" not in text
    assert json.loads(text) == result["structuredContent"]


def test_resource_text_is_sent_whole(tmp_path, monkeypatch, capsys):
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "resources/read",
        "params": {"uri": mcp.SAFE_WORKFLOW_URI},
    }

    reply = _serve(monkeypatch, capsys, tmp_path, [json.dumps(request)])[0]

    assert reply["result"]["contents"][0]["text"] == mcp.SAFE_WORKFLOW


@pytest.mark.parametrize(
    "prompt",
    [
        "Key sk-synthetickeyです was rejected",
        "Sent Bearer abcdefghij0123456789 and sk-synthetickeyé\nnext line",
    ],
)
def test_serialized_json_text_masks_a_key_that_only_its_escapes_delimit(
    prompt, tmp_path, monkeypatch, capsys
):
    _migrate_rows(monkeypatch)
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "name": "bench",
                "prompt": prompt,
                "models": [{"provider": "openai", "model": "old"}],
            }
        )
    )

    result = _stdio_call(
        monkeypatch,
        capsys,
        tmp_path,
        {"name": "migrate_plan", "arguments": {"config": "benchmark.json"}},
    )[0]["result"]

    text = result["content"][-1]["text"]
    assert "synthetickey" not in text
    assert json.loads(text) == result["structuredContent"]
