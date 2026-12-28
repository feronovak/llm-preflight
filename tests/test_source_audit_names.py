"""The scan prints a model name only when the bundled tables hold it."""

import contextlib
import json
import subprocess
import sys
from collections import Counter
from datetime import date
from pathlib import Path

import pytest

from llm_preflight import cli, mcp, retirement_pr
from llm_preflight.pricing import PUBLIC_PRICING
from llm_preflight.retirements import PUBLIC_RETIREMENTS
from llm_preflight.scan import audit, formats, positions, python
from llm_preflight.scan.audit import audit_source, audit_source_text

TODAY = date(2026, 12, 23)
MARK = "zzmark"

# The marker as a value, key, list item, comment, and in front of and behind a
# real ID. None of it may reach an output.
FILES = {
    "a.yaml": (
        "model: zzmark-1\n"
        "zzmark_model: zzmark-2\n"
        'model_zzmark: "o1-zzmark"\n'
        "models:\n  - zzmark-3\n  - openai/zzmark/gpt-4o\n  - zzmark/gpt-4o\n"
        "# model: zzmark-4\n"
        "default_model: gpt-4o-zzmark\n"
        "backup_model: zzmark-gpt-4o\n"
        "other_model: gpt-4o:zzmark-5\n"
        "last_model: gpt-4o@zzmark-6\n"
        'DB_PASSWORD: "claude-zzmark"\n'  # pragma: allowlist secret
        "secrets:\n  model: zzmark-7\n"
        "zzmark_model_id: ${ZZ}\n"
        "model_name: claude-sonnet-4-latest\n"
    ),
    "b.json": json.dumps(
        {
            "zzmark_model": "zzmark-8",
            "models": ["zzmark-9", "gpt-4o/zzmark-10"],
            "model": {"zzmark": "zzmark-11"},
        },
        indent=1,
    ),
    "c.toml": (
        '# zzmark\nmodel = "zzmark-12"\n[models]\nzzmark = "zzmark-13"\n'
        '[zzmark]\nzzmark_model = "gpt-zzmark"\n'
    ),
    "d.ts": (
        "// model: zzmark-14\n"
        'const zzmark = { model: "zzmark-15", models: ["zzmark-16"] };\n'
        'const m = "gemini-zzmark";\n'
        "const zzmarkModel = `${zzmark}`;\n"
    ),
    "e.js": 'const model = process.env.ZZ || "zzmark-17";\n',
    "f.py": (
        "import openai\n"
        '# model="zzmark-18"\n'
        'MODEL = "zzmark-19"\n'
        'client.chat.completions.create(model="zzmark-20", prompt="zzmark")\n'
        'x = {"zzmark_model": "grok-zzmark"}\n'
    ),
    "g.py": 'print "py2"\nMODEL = "zzmark-21"\nzzmark_model = "zzmark-22"\n',
    "h.py": 'MODEL = "claude-3-opus-20240229"\n',
}

CONFIG = {"prompt": "x", "models": [{"provider": "mock", "model": "local"}]}


def _git(root, *command):
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", *identity, *command], cwd=root, check=True)


def _project(root):
    (root / "benchmark.json").write_text(json.dumps(CONFIG))
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    for name, text in FILES.items():
        (root / name).write_text(text)


def _cli(monkeypatch, capsys, *arguments):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *arguments])
    with contextlib.suppress(SystemExit):
        cli.main()
    captured = capsys.readouterr()
    return captured.out + captured.err


@pytest.mark.parametrize(
    "arguments",
    [
        ["--audit-source", "."],
        ["--audit-source", ".", "--all"],
        ["--audit-source", ".", "--json"],
        ["benchmark.json", "--change-plan", "HEAD"],
        ["benchmark.json", "--change-plan", "HEAD", "--json"],
    ],
    ids=["audit", "audit-all", "audit-json", "plan", "plan-json"],
)
def test_no_surface_prints_text_from_a_scanned_file(
    monkeypatch, tmp_path, capsys, arguments
):
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)

    output = _cli(monkeypatch, capsys, *arguments)

    assert "a.yaml" in output or "preflight signals" in output or "Decision" in output
    assert MARK not in output.casefold()


def test_the_mcp_audit_prints_no_text_from_a_scanned_file(tmp_path):
    _project(tmp_path)
    params = {"name": "audit_source", "arguments": {"all": True}}

    result = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        tmp_path,
    )["result"]

    assert result["structuredContent"]["files_scanned"] >= len(FILES)
    assert MARK not in json.dumps(result).casefold()


def test_retirement_pr_prints_no_text_from_a_scanned_file(
    monkeypatch, tmp_path, capsys
):
    _project(tmp_path)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "files")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: TODAY)
    body = tmp_path.parent / f"{tmp_path.name}-body.md"

    output = _cli(
        monkeypatch, capsys, "retirement-pr", "--source", ".", "--body", str(body)
    )

    result = retirement_pr.run(
        root=tmp_path,
        config=None,
        today=TODAY,
        plan_for=lambda path: {},
        smoke_for=lambda path: {},
        allow_dirty=True,
    )
    assert "claude-3-opus-20240229" in output + body.read_text()
    assert MARK not in (output + body.read_text() + json.dumps(result)).casefold()


def _allowed_names():
    """Every bundled ID and alias form, built from the two tables alone."""
    ids = {model for _, model in (*PUBLIC_PRICING, *PUBLIC_RETIREMENTS)}
    for provider, model in PUBLIC_RETIREMENTS:
        if provider == "anthropic" and model[-9:-8] == "-" and model[-8:].isdigit():
            ids |= {model[:-9], f"{model[:-9]}-latest", f"{model[:-9]}-0"}
        if provider == "openai" and model[-11:-10] == "-" and model[-2:].isdigit():
            ids.add(model[:-11])
    return {model.casefold() for model in ids}


def test_a_printed_model_name_is_always_in_the_bundled_tables(tmp_path):
    allowed = _allowed_names()
    bundled = sorted({model for _, model in (*PUBLIC_PRICING, *PUBLIC_RETIREMENTS)})
    written = [
        shape.format(model)
        for model in [*bundled, "claude-sonnet-4-latest", "o1-zzmark"]
        for shape in (
            "{}",
            "openai/{}",
            "zzmark/{}",
            "{}-zzmark",
            "zzmark-{}",
            "{}:zzmark",
            "{}@zzmark",
            "{}/zzmark",
        )
    ]
    text = "".join(f"model: {value}\n" for value in written)

    references = audit_source_text(tmp_path / "c.yaml", text, TODAY)["references"]

    assert len(references) > len(bundled)
    for reference in references:
        name = reference["model"]
        if name is not None:
            assert name.rsplit("/", 1)[-1].casefold() in allowed, name
            assert MARK not in name


def test_scan_entries_have_only_the_documented_keys(tmp_path):
    (tmp_path / "c.yaml").write_text(FILES["a.yaml"])

    audit = audit_source(tmp_path, TODAY)

    for item in audit["references"]:
        assert set(item) == {
            "path",
            "line",
            "provider",
            "model",
            "status",
            "confidence",
            "retirement",
        }
    assert audit["unresolved"]
    for item in audit["unresolved"]:
        assert set(item) == {"path", "line", "kind"}


def test_a_reference_with_a_verdict_always_has_a_name(tmp_path):
    text = "".join(
        f"model: {model}\n" for _, model in PUBLIC_RETIREMENTS if " " not in model
    )

    references = audit_source_text(tmp_path / "c.yaml", text, TODAY)["references"]

    judged = [r for r in references if r["retirement"]["status"] != "unknown"]
    assert judged
    assert all(item["model"] for item in judged)


@pytest.mark.parametrize(
    "written",
    [
        "openai/zzmark/gpt-4o",
        "zzmark/claude-3-opus-20240229",
        "gpt-4o:zzmark",
    ],
)
def test_an_id_behind_unknown_text_gets_no_verdict_and_no_name(tmp_path, written):
    references = audit_source_text(tmp_path / "c.yaml", f"model: {written}\n", TODAY)[
        "references"
    ]

    assert [(r["model"], r["retirement"]["status"]) for r in references] == [
        (None, "unknown")
    ]


@pytest.mark.parametrize("written", ["OpenAI/gpt-4-0314", "models/gemini-2.5-pro"])
def test_a_known_prefix_in_any_case_keeps_the_verdict(tmp_path, written):
    references = audit_source_text(tmp_path / "c.yaml", f"model: {written}\n", TODAY)[
        "references"
    ]

    assert [(r["model"], r["retirement"]["status"]) for r in references] == [
        (written, "retired")
    ]


def test_all_lists_a_priced_model_without_a_retirement_row(
    monkeypatch, tmp_path, capsys
):
    (tmp_path / "c.yaml").write_text("model: gpt-6.1-sol\n")
    monkeypatch.chdir(tmp_path)

    assert "gpt-6.1-sol" in _cli(monkeypatch, capsys, "--audit-source", ".", "--all")


def test_an_id_with_a_version_suffix_keeps_only_the_bundled_stem(tmp_path):
    references = audit_source_text(
        tmp_path / "c.yaml", "model: gpt-4o@zzmark\n", TODAY
    )["references"]

    assert [r["model"] for r in references] == ["gpt-4o"]


@pytest.mark.parametrize(
    "written",
    [
        "GPT-4O",
        "GPT-6.1-SOL",
        "openai/gpt-4o",
        "openrouter/openai/gpt-4o",
        "claude-sonnet-4-latest",
        "anthropic.claude-sonnet-4-20250514-v1:0",
        "MiniMax-M4",
    ],
)
def test_a_bundled_id_keeps_its_name(tmp_path, written):
    references = audit_source_text(tmp_path / "c.yaml", f"model: {written}\n", TODAY)[
        "references"
    ]

    assert [r["model"] for r in references] == [written]


@pytest.mark.parametrize(
    "text",
    [
        "secrets:\n  model: zzmark-1\n",
        "first_pass:\n  model: zzmark-1\n",
        '{"api_keys": {"model": "zzmark-1"}}\n',
    ],
)
def test_an_unknown_model_below_a_secret_key_is_counted_without_its_name(
    tmp_path, text
):
    suffix = "json" if text.startswith("{") else "yaml"

    report = audit_source_text(tmp_path / f"c.{suffix}", text, TODAY)

    assert [r["model"] for r in report["references"]] == [None]
    assert report["coverage"]["unknown"] == 1


def test_unknown_models_keep_exit_codes_and_change_plan_triggers(
    monkeypatch, tmp_path, capsys
):
    (tmp_path / "benchmark.json").write_text(json.dumps(CONFIG))
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    (tmp_path / "a.yaml").write_text("model: zzmark-1\n")
    monkeypatch.chdir(tmp_path)

    audit = audit_source(tmp_path, TODAY)
    plan = json.loads(
        _cli(monkeypatch, capsys, "benchmark.json", "--change-plan", "HEAD", "--json")
    )["change_plan"]

    assert audit["decision"] == "none"
    assert plan["requires_preflight_review"] is True
    assert [(t["model"], t["line"]) for t in plan["triggers"]] == [(None, 1)]


def test_the_bundled_ids_are_collected_once_per_file(monkeypatch):
    collected = []

    def counted():
        collected.append(None)
        return frozenset()

    for module in (positions, python, formats, audit):
        monkeypatch.setattr(module, "bundled_ids", counted)
    text = "".join(f"model_key: zz-{index}\nmodel: zz-{index}\n" for index in range(50))

    audit_source_text(Path("c.yaml"), text)

    assert len(collected) == 2  # once to read the file, once to name its models


def test_the_bundled_id_set_is_built_once(tmp_path):
    for name in ("a.py", "b.py"):
        (tmp_path / name).write_text('model = get("MODEL") or "gpt-4o"\n' * 20)
    positions.bundled_ids.cache_clear()

    audit_source(tmp_path, today=TODAY)

    assert positions.bundled_ids.cache_info().misses == 1


def test_a_python_file_is_parsed_once_per_scan(tmp_path, monkeypatch):
    source = 'import anthropic\nclient.messages.create(model="claude-zz-1")\n'
    (tmp_path / "a.py").write_text(source)
    counts = Counter()

    def counted(name):
        real = getattr(python, name)

        def run(*arguments):
            counts[name] += 1
            return real(*arguments)

        monkeypatch.setattr(python, name, run)

    counted("parse_source")
    counted("relevant_nodes")

    # Twice: nothing read from a file is kept for the next scan.
    for _ in range(2):
        audit = audit_source(tmp_path, today=TODAY)

    assert [call["line"] for call in audit["call_sites"]] == [2]
    assert counts == {"parse_source": 2, "relevant_nodes": 2}


@pytest.mark.parametrize(
    "text", ['model: "glm-5-2"\n', "model: glm-5-2\n"], ids=["quoted", "plain"]
)
def test_an_exact_bundled_id_takes_its_own_provider_not_its_prefixes(tmp_path, text):
    (tmp_path / "c.yaml").write_text(text, encoding="utf-8")

    (reference,) = audit_source(tmp_path, today=TODAY)["references"]

    assert (reference["provider"], reference["retirement"]["status"]) == (
        "mistral",
        "retired",
    )
