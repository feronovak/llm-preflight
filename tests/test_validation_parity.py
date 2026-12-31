"""Plan and run must agree on admission and selected work, across both APIs."""

import json
import sys

import pytest

from llm_preflight import cli, client, mcp

# CLI refusals exit 2. MCP reports a tool error except for plan budget
# violations, which are normal results with ok=false and a reason.
CASES = [
    ("valid", {}, None),
    ("zero", {"repetitions": 0}, "'repetitions' is 0"),
    ("invalid", {"request": {"temperature": "hot"}}, "temperature"),
    ("unknown", {"max_estimated_cost_usd": 1}, "cannot enforce max_estimated_cost_usd"),
    ("cap", {"repetitions": 2, "max_requests": 1}, "exceed max_requests"),
    (
        "selection",
        {
            "profiles": ["chosen"],
            "prompts": [
                {"name": "other", "prompt": "Do not send"},
                {"name": "chosen", "prompt": "Selected"},
            ],
        },
        None,
    ),
]


def _cli(path, plan, monkeypatch, capsys):
    argv = ["llm-preflight", str(path), "--no-env-file", "--json"]
    monkeypatch.setattr(sys, "argv", [*argv, "--dry-run" if plan else "--no-save"])
    code = 0
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    out, err = capsys.readouterr()
    return code, out + err, json.loads(out) if out and code in (0, 3) else {}


def _mcp(path, plan):
    params = {
        "name": "dry_run_plan" if plan else "run_preflight",
        "arguments": {"config": path.name},
    }
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    result = mcp._response(message, path.parent)["result"]
    return (
        result.get("isError", False),
        json.dumps(result),
        result.get("structuredContent", {}),
    )


@pytest.mark.parametrize("interface", ["cli", "mcp"])
@pytest.mark.parametrize("plan", [True, False], ids=["plan", "run"])
@pytest.mark.parametrize(
    ("name", "settings", "reason"), CASES, ids=[case[0] for case in CASES]
)
def test_validation_matrix(
    tmp_path, monkeypatch, capsys, interface, plan, name, settings, reason
):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "case.json"
    config = {
        "models": [{"provider": "mock", "model": "unpriced", "response": "ok"}],
        "warmups": 0,
        "request": {"retry": {"max_attempts": 1}},
        "repetitions": 1,
        **settings,
    }
    if name != "selection":
        config["prompt"] = "Default"
    path.write_text(json.dumps(config), encoding="utf-8")
    sends = []
    original = client.MockClient.run

    def record(self, prompt, request_options):
        sends.append(prompt)
        return original(self, prompt, request_options)

    monkeypatch.setattr(client.MockClient, "run", record)
    if interface == "cli":
        code, text, payload = _cli(path, plan, monkeypatch, capsys)
        # A completed mock run is always inconclusive as live evidence.
        assert code == (2 if reason else 0 if plan else 3), text
    else:
        error, text, payload = _mcp(path, plan)
        budget_report = plan and name in {"unknown", "cap"}
        assert error is (bool(reason) and not budget_report), text
        if plan and not error:
            assert payload["ok"] is (reason is None)
    if reason:
        assert reason in text
    elif plan:
        assert payload["possible_requests"] == 1
        assert payload["tests"] == (
            ["chosen"] if name == "selection" else ["config prompt"]
        )
    else:
        assert payload["decision"]["state"] == "inconclusive"
    expected = "Selected" if name == "selection" else "Default"
    assert sends == ([] if plan or reason else [expected])
