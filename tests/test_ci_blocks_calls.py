"""`--fail-on-call-sites` cannot be turned green by a data file in the repository."""

import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from llm_preflight import cli, mcp, model_data, retirements

TODAY = date(2026, 12, 26)
URL = "https://example.com/models"
DEFAULT = ".llm-preflight/models.json"
OLD = "claude-opus-4-5-20251101"
NEW = "claude-opus-5-6"
HAIKU = "claude-haiku-4-5-20251001"
ROW = {"status": "active", "as_of": TODAY.isoformat(), "source_url": URL}
PREFILL_OK = {"accepts": True, "source_url": URL}
BEHAVIOUR = {
    "behaviours": {
        "anthropic": {
            NEW: {"as_of": TODAY.isoformat(), "assistant_prefill": PREFILL_OK}
        }
    }
}
BUNDLE = json.loads(model_data.bundled_text())
PREFILL_RULE = BUNDLE["call_rules"]["anthropic"]["messages"]["assistant_prefill"]


def _retirement(**row):
    return {"retirements": {"anthropic": {OLD: row}}}


CLEARING = {
    "call rule": {
        "call_rules": {
            "anthropic": {
                "messages": {"assistant_prefill": {**PREFILL_RULE, "roles": ["none"]}}
            }
        }
    },
    "behaviour": BEHAVIOUR,
    "active": _retirement(**ROW),
    "replacement": _retirement(
        **ROW | {"status": "deprecated", "replacement": HAIKU},
        retirement_date="2027-01-22",
    ),
}


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(retirements, "today_utc", lambda: TODAY)
    return tmp_path


def _call(model=OLD):
    return (
        f"client.messages.create(model={model!r}, max_tokens=10, messages="
        "[{'role': 'user', 'content': 'a'}, {'role': 'assistant', 'content': '{'}])\n"
    )


def _source(root, *calls):
    (root / "app.py").write_text("import anthropic\n" + "".join(calls or [_call()]))


def _overlay(root, sections, path=DEFAULT):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"schema_version": 1, **sections}))


def _audit(monkeypatch, capsys, *flags):
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", "app.py", *flags]
    )
    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _gate(monkeypatch, capsys, *flags):
    return _audit(monkeypatch, capsys, "--ci", "--fail-on-call-sites", *flags)


def _exit_line(text):
    (line,) = [x for x in text.splitlines() if x.startswith("Exit ")]
    return line


@pytest.mark.parametrize("kind", CLEARING)
def test_default_file_cannot_clear_a_breaking_call(project, monkeypatch, capsys, kind):
    _source(project)
    _overlay(project, CLEARING[kind])

    code, out, _ = _gate(monkeypatch, capsys)
    assert code == 1, out
    assert f"({OLD}); {DEFAULT} was found by default" in _exit_line(out)
    assert "need review" not in _exit_line(out)
    assert "By the bundled data alone:" in out

    code, out, err = _gate(monkeypatch, capsys, "--json")
    assert code == 1
    assert json.loads(out)["call_sites"][0]["bundled"]["result"] == "still_breaks"
    assert _exit_line(err).startswith("Exit 1 (--ci): ")
    assert f"--models-data {DEFAULT}" in _exit_line(err)


@pytest.mark.parametrize("kind", CLEARING)
@pytest.mark.parametrize("path", ["mine.json", DEFAULT])
def test_named_file_still_decides_calls(project, monkeypatch, capsys, kind, path):
    _source(project)
    _overlay(project, CLEARING[kind], path)

    code, out, err = _gate(monkeypatch, capsys, "--models-data", path)

    assert code != 1, out
    assert "was found by default" not in out + err


@pytest.mark.parametrize(
    ("calls", "named"),
    [
        ([_call()], f"1 call still breaks by the bundled data ({OLD})"),
        (
            [_call(), _call(HAIKU)],
            f"1 call still breaks by the bundled data ({OLD})",
        ),
        (
            [_call(), _call("zz/" + OLD)],
            f"2 calls still break by the bundled data (a model not shown, {OLD})",
        ),
    ],
)
def test_exit_line_names_the_model_and_the_flag(
    project, monkeypatch, capsys, calls, named
):
    _source(project, *calls)
    _overlay(project, BEHAVIOUR)

    _, out, _ = _gate(monkeypatch, capsys)

    assert named in _exit_line(out)
    assert f"--models-data {DEFAULT} can" in _exit_line(out)


def test_file_can_still_make_a_call_break(project, monkeypatch, capsys):
    _source(project, _call(HAIKU))
    refused = {"accepts": False, "source_url": URL}
    row = {"as_of": TODAY.isoformat(), "assistant_prefill": refused}
    _overlay(project, {"behaviours": {"anthropic": {HAIKU: row}}})

    code, out, _ = _gate(monkeypatch, capsys, "--json")

    site = json.loads(out)["call_sites"][0]
    assert (code, site["result"]) == (1, "still_breaks")
    assert "bundled" not in site


@pytest.mark.parametrize("sections", [None, {"prices": {}}])
def test_bundled_key_only_when_the_file_cleared_a_break(
    project, monkeypatch, capsys, sections
):
    _source(project)
    if sections:
        _overlay(project, sections)

    _, out, _ = _gate(monkeypatch, capsys, "--json")

    assert "bundled" not in json.loads(out)["call_sites"][0]


def test_to_a_model_only_the_file_holds(project, monkeypatch, capsys):
    _source(project)
    row = {"as_of": TODAY.isoformat(), "assistant_prefill": PREFILL_OK}
    _overlay(project, {"behaviours": {"anthropic": {"claude-mine": row}}})

    code, out, _ = _gate(monkeypatch, capsys, "--json", "--to", "claude-mine")

    assert code != 2, out
    assert "bundled" not in json.loads(out)["call_sites"][0]


@pytest.mark.parametrize("tool", ["audit_source", "migrate_plan"])
def test_call_the_file_cleared_survives_the_cut(project, tool):
    # Twenty-five calls that only need the new ID sort ahead of it without its mark.
    plain = f"client.messages.create(model={OLD!r}, max_tokens=10, messages=[])\n"
    _source(project, *[plain] * 25, _call())
    _overlay(project, BEHAVIOUR)
    config = {"prompt": "hi", "models": [{"provider": "anthropic", "model": OLD}]}
    (project / "bench.json").write_text(json.dumps(config))
    subprocess.run(["git", "init", "-q"], check=True)  # migrate_plan reads a work tree
    arguments = {"config": "bench.json"} if tool == "migrate_plan" else {}
    params = {"name": tool, "arguments": arguments}

    response = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        project,
    )

    content = response["result"]["structuredContent"]
    assert "call_sites" in content, content
    sites = content["call_sites"]
    assert len(sites) == 25
    assert any("bundled" in site for site in sites)


@pytest.mark.parametrize(
    "path",
    [
        "llm_preflight/commands/init.py",
        "plugins/llm-preflight/skills/llm-preflight/SKILL.md",
        "docs/automation/coding-agents.md",
        "docs/automation/mcp.md",
        "llm_preflight/mcp.py",
        "llm_preflight/scan/audit.py",
    ],
)
def test_agent_texts_name_bundled(path):
    assert "`bundled`" in (Path(__file__).parent.parent / path).read_text()
