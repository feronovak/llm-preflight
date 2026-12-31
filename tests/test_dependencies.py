"""Architectural invariants, including imports nested inside functions."""

import ast
from importlib.util import resolve_name
from pathlib import Path


def _imports(path, package):
    for node in ast.walk(ast.parse(path.read_bytes())):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            yield base
            yield from (f"{base}.{alias.name}" for alias in node.names)


def _import_graph():
    root = Path(__file__).resolve().parents[1] / "llm_preflight"
    graph = {}
    for path in root.rglob("*.py"):
        parts = path.relative_to(root.parent).with_suffix("").parts
        module = parts[:-1] if parts[-1] == "__init__" else parts
        graph[".".join(module)] = set(_imports(path, ".".join(parts[:-1])))
    return graph


def test_planning_does_not_depend_on_execution():
    graph = _import_graph()
    pending = [["llm_preflight.plan"]]
    seen = set()
    while pending:
        path = pending.pop()
        module = path[-1]
        assert module != "llm_preflight.runner", " -> ".join(path)
        if module not in seen:
            seen.add(module)
            pending.extend([*path, name] for name in graph[module] if name in graph)


def test_http_adapters_share_one_transport():
    from llm_preflight import client, transport

    for adapter in (
        client.OpenAICompatibleClient,
        client.OpenAIResponsesClient,
        client.NativeTextClient,
        client.FoundryClient,
        client.CohereClient,
        client.AnthropicClient,
        client.GeminiClient,
    ):
        assert adapter.run is transport.HTTPTransport.run
        assert adapter._send is transport.HTTPTransport._send
    assert "llm_preflight.client" not in _import_graph()["llm_preflight.transport"]
