import json

from llm_preflight import (
    mcp,
)

META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}


def _tool(workspace, name, arguments, meta=None):
    params = {"name": name, "arguments": arguments}
    if meta is not None:
        params["_meta"] = meta
    return mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        workspace,
    )


def _validate(tmp_path):
    response = _tool(tmp_path, "validate_config", {"config": "benchmark.json"})
    assert response["result"]["isError"] is False
    return response["result"]["structuredContent"]


def _serve(monkeypatch, capsys, workspace, lines):
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO("".join(f"{x}\n" for x in lines)))
    mcp.main(["--workspace", str(workspace)])
    return [json.loads(x) for x in capsys.readouterr().out.splitlines()]


def _tool_call(workspace, name, arguments):
    return mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        workspace,
    )
