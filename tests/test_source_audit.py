import gc
import json
import os
import shutil
import subprocess
import sys
import tracemalloc
from datetime import date
from pathlib import Path

import pytest

from llm_preflight import cli, retirements
from llm_preflight.commands import audit as audit_command
from llm_preflight.reporting import audit_exit_code, format_audit_source
from llm_preflight.scan.audit import audit_source, audit_source_text
from llm_preflight.scan.files import project_files

TODAY = date(2026, 10, 9)


def _without_retirement(references):
    return [{k: v for k, v in item.items() if k != "retirement"} for item in references]


def test_source_audit_reports_literal_model_ids_without_network(tmp_path):
    (tmp_path / "app.py").write_text(
        'fast = "gpt-5.4-mini"\nlegacy = "claude-3-opus"\n'
    )

    report = audit_source(tmp_path, today=TODAY)

    assert report["network_accessed"] is False
    assert _without_retirement(report["references"]) == [
        {
            "path": "app.py",
            "line": 1,
            "provider": "openai",
            "model": "gpt-5.4-mini",
            "status": "pricing_known",
            "confidence": "official_snapshot",
        },
        {
            "path": "app.py",
            "line": 2,
            "provider": "anthropic",
            "model": "claude-3-opus",
            "status": "pricing_unknown",
            "confidence": "unknown",
        },
    ]
    assert report["references"][0]["retirement"]["status"] == "unknown"
    assert report["ok"] is False
    assert report["confidence"] == "limited_static_pricing_and_retirement"
    assert report["retirement_snapshot"]["providers"] == [
        "anthropic",
        "bedrock",
        "foundry",
        "gemini",
        "meta",
        "minimax",
        "mistral",
        "openai",
    ]
    assert any("not a verdict" in note for note in report["notes"])


def test_source_audit_detects_provider_prefixed_and_unquoted_yaml_model_ids(tmp_path):
    (tmp_path / "models.yaml").write_text(
        "model: gpt-5.5\nmodel: anthropic/claude-sonnet-5\nmodel: x-ai/grok-4.3\n"
        "model: deepseek-flash\nmodel: qwen3.8-max\nmodel: jev-latest\n"
    )

    report = audit_source(tmp_path)

    assert [(item["line"], item["model"]) for item in report["references"]] == [
        (1, "gpt-5.5"),
        (2, "anthropic/claude-sonnet-5"),
        (3, "x-ai/grok-4.3"),
        (4, "deepseek-flash"),
        (5, "qwen3.8-max"),
        (6, "jev-latest"),
    ]


def test_source_audit_ignores_bare_model_prefix_fragments(tmp_path):
    (tmp_path / "app.py").write_text('prefix = "gpt-"\nother = "claude-"\n')

    assert audit_source(tmp_path)["references"] == []


def test_source_audit_recognizes_glm_5_3_and_routed_id(tmp_path):
    (tmp_path / "app.py").write_text('native = "glm-5.3"\nrouted = "z-ai/glm-5.3"\n')
    report = audit_source(tmp_path)
    assert [r["model"] for r in report["references"]] == ["glm-5.3", "z-ai/glm-5.3"]
    assert all(r["provider"] == "zai" for r in report["references"])
    assert report["references"][0]["status"] == "pricing_known"


def test_source_audit_ignores_paths_and_commented_yaml(tmp_path):
    (tmp_path / "app.py").write_text('path = "docs/gpt-4-notes.md"\n')
    (tmp_path / "models.yaml").write_text("# model: gpt-4o-mini\n")

    assert audit_source(tmp_path)["references"] == []


URL = "https://example.test/deprecations"
TABLE = {
    ("openai", "gpt-gone"): {
        "status": "deprecated",
        "retirement_date": "2026-10-01",
        "replacement": "gpt-new",
        "as_of": "2026-10-01",
        "source_url": URL,
    },
    ("openai", "gpt-going"): {
        "status": "deprecated",
        "retirement_date": "2027-04-01",
        "as_of": "2026-10-01",
        "source_url": URL,
    },
    ("openai", "gpt-new"): {
        "status": "active",
        "as_of": "2026-10-01",
        "source_url": URL,
    },
    ("anthropic", "claude-fine"): {
        "status": "active",
        "as_of": "2026-10-01",
        "source_url": URL,
    },
}


def test_source_audit_attaches_retirement_verdicts_and_a_decision(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    (tmp_path / "app.py").write_text(
        'a = "gpt-gone"\nb = "gpt-going"\nc = "claude-fine"\nd = "gpt-mystery"\n'
    )
    (tmp_path / "other.py").write_text('e = "gpt-gone"\n')

    report = audit_source(tmp_path, today=TODAY)

    by_model = {item["model"]: item["retirement"] for item in report["references"]}
    assert by_model["gpt-gone"]["status"] == "retired"
    assert by_model["gpt-going"]["status"] == "retiring"
    assert by_model["claude-fine"]["status"] == "active"
    assert by_model[None]["status"] == "unknown"
    assert report["decision"] == "fail"
    assert [(f["path"], f["model"]) for f in report["findings"]] == [
        ("app.py", "gpt-gone"),
        ("app.py", "gpt-going"),
        ("app.py", "claude-fine"),
        ("app.py", None),
        ("other.py", "gpt-gone"),
    ]
    assert report["next_commands"] == [
        'llm-preflight --quick "<your prompt>" --models openai:gpt-gone,openai:gpt-new --dry-run'
    ]


@pytest.mark.parametrize(
    "known, unknown, decision",
    [(1, 1, "pass"), (1, 2, "none"), (0, 2, "none")],
    ids=["equal", "one-more", "all-unknown"],
)
def test_mostly_unknown_is_not_a_pass(tmp_path, monkeypatch, known, unknown, decision):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    ids = ["gpt-new"] * known + ["gpt-5.4-mini"] * unknown
    (tmp_path / "app.py").write_text("".join(f'model = "{i}"\n' for i in ids))

    report = audit_source(tmp_path, today=TODAY)

    assert report["decision"] == decision
    assert report["ok"] is (decision == "pass")
    first = format_audit_source(report).splitlines()[0]
    total = known + unknown
    said = f"none ({unknown} of {total} model references have no snapshot row)"
    assert (said in first) is (decision == "none")
    assert audit_exit_code(report, False) == 0


@pytest.mark.parametrize(
    "model, decision",
    [
        ("gpt-new", "pass"),
        ("gpt-gone", "fail"),
        ("gpt-going", "inconclusive"),
        ("gpt-5.4-mini", "none"),
    ],
)
def test_ok_is_true_only_for_pass(tmp_path, monkeypatch, model, decision):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    # Unknown ones outnumber: only a pass gives way, not fail or inconclusive.
    ids = [model, "gpt-5.4-mini", "gpt-5.4-mini"] if decision != "pass" else [model]
    text = "".join(f'model = "{i}"\n' for i in ids)
    (tmp_path / "app.py").write_text(text)

    for report in (
        audit_source(tmp_path, today=TODAY),
        audit_source_text(Path("app.py"), text, today=TODAY),
    ):
        assert report["decision"] == decision
        assert report["ok"] is (decision == "pass")


def test_ok_is_false_when_a_file_could_not_be_read(tmp_path, monkeypatch):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    (tmp_path / "app.py").write_text('model = "gpt-new"\n')
    (tmp_path / "bad.py").write_bytes(b"\xff\xfe")

    report = audit_source(tmp_path, today=TODAY)

    assert report["decision"] == "inconclusive"
    assert report["ok"] is False


def test_source_audit_findings_exclude_priced_models_with_unknown_retirement(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    (tmp_path / "app.py").write_text('fast = "gpt-5.4-mini"\n')

    report = audit_source(tmp_path, today=TODAY)

    assert report["references"][0]["status"] == "pricing_known"
    assert report["findings"] == []
    assert report["decision"] == "none"


def test_unmapped_alias_is_a_finding(tmp_path, monkeypatch):
    dated = {
        ("openai", "gpt-5.4-mini-2026-03-17"): {
            "status": "active",
            "as_of": "2026-10-01",
            "source_url": URL,
        }
    }
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", dated)
    (tmp_path / "app.py").write_text('fast = "gpt-5.4-mini"\n')

    report = audit_source(tmp_path, today=TODAY)

    assert report["references"][0]["status"] == "pricing_known"
    assert report["references"][0]["retirement"]["status"] == "alias_unmapped"
    assert [f["model"] for f in report["findings"]] == ["gpt-5.4-mini"]
    assert report["decision"] == "inconclusive"


def test_source_audit_lists_a_priced_model_with_a_stale_row_as_a_finding(
    tmp_path, monkeypatch
):
    stale_table = {
        ("openai", "gpt-5.4-mini"): {
            "status": "active",
            "as_of": "2026-01-01",
            "source_url": URL,
        }
    }
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", stale_table)
    (tmp_path / "app.py").write_text('fast = "gpt-5.4-mini"\n')

    report = audit_source(tmp_path, today=TODAY)

    assert report["references"][0]["status"] == "pricing_known"
    assert report["references"][0]["retirement"]["status"] == "stale"
    assert [(f["path"], f["model"]) for f in report["findings"]] == [
        ("app.py", "gpt-5.4-mini")
    ]
    assert report["decision"] == "inconclusive"


def test_source_audit_is_inconclusive_when_only_retiring_ids_are_found(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    (tmp_path / "app.py").write_text('b = "gpt-going"\n')

    assert audit_source(tmp_path, today=TODAY)["decision"] == "inconclusive"


def test_source_audit_text_carries_the_same_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)

    report = audit_source_text(tmp_path / "app.py", 'a = "gpt-gone"\n', today=TODAY)

    assert report["references"][0]["retirement"]["status"] == "retired"
    assert report["decision"] == "fail"
    assert report["next_commands"]
    assert report["confidence"] == "limited_static_pricing_and_retirement"


def test_source_audit_defaults_today_to_the_current_date(tmp_path):
    (tmp_path / "app.py").write_text('a = "gpt-5.4-mini"\n')
    assert audit_source(tmp_path)["decision"] in {
        "none",
        "pass",
        "inconclusive",
        "fail",
    }


def test_source_audit_notes_name_every_provider_in_the_retirement_snapshot():
    note = next(
        note
        for note in audit_source_text(Path("app.py"), "")["notes"]
        if note.startswith("Retirement verdicts")
    )

    # The scan has no Foundry or Bedrock model prefix, so it never reports their verdicts.
    for provider in set(retirements.RETIREMENT_PROVIDERS) - {"foundry", "bedrock"}:
        assert provider in note.casefold()


requires_git = pytest.mark.skipif(
    shutil.which("git") is None, reason="git is not installed"
)


def _git(workspace, *args):
    subprocess.run(
        ["git", *args], cwd=workspace, check=True, text=True, capture_output=True
    )


def _repository(workspace):
    workspace.mkdir()
    _git(workspace, "init", "-q")
    _git(workspace, "config", "user.email", "test@example.invalid")
    _git(workspace, "config", "user.name", "Test User")
    return workspace


@requires_git
def test_source_audit_in_a_git_work_tree_skips_ignored_files(tmp_path, monkeypatch):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    repo = _repository(tmp_path / "repo")
    (repo / ".gitignore").write_text("scratch/\n")
    (repo / "app.py").write_text('a = "gpt-going"\n')
    _git(repo, "add", ".gitignore", "app.py")
    _git(repo, "commit", "-q", "-m", "initial")
    (repo / "new.py").write_text('b = "gpt-going"\n')
    (repo / "scratch").mkdir()
    (repo / "scratch" / "old.py").write_text('c = "gpt-gone"\n')

    report = audit_source(repo, today=TODAY)

    assert report["file_selection"] == "git"
    assert report["files_scanned"] == 2
    assert [(item["path"], item["model"]) for item in report["references"]] == [
        ("app.py", "gpt-going"),
        ("new.py", "gpt-going"),
    ]
    assert report["decision"] == "inconclusive"


@requires_git
def test_source_audit_decision_on_unignored_files_matches_the_filesystem_walk(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    repo = _repository(tmp_path / "repo")
    (repo / ".gitignore").write_text("*.local.json\n")
    (repo / "app.py").write_text('a = "gpt-gone"\nb = "gpt-mystery"\n')
    (repo / "pkg").mkdir()
    (repo / "pkg" / "models.yaml").write_text("model: gpt-going\n")
    (repo / "results").mkdir()
    (repo / "results" / "run.json").write_text('{"model": "gpt-new"}\n')
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")
    (repo / "draft.local.json").write_text('{"model": "gpt-new"}\n')

    from_git = audit_source(repo, today=TODAY)
    (repo / "draft.local.json").unlink()
    monkeypatch.setattr(shutil, "which", lambda name: None)
    from_walk = audit_source(repo, today=TODAY)

    assert from_git["file_selection"] == "git"
    assert from_walk["file_selection"] == "filesystem"
    for key in ("references", "findings", "decision", "next_commands"):
        assert from_git[key] == from_walk[key]


@requires_git
def test_source_audit_audits_a_subdirectory_of_a_git_work_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    repo = _repository(tmp_path / "repo")
    (repo / ".gitignore").write_text("build/\n")
    (repo / "pkg" / "build").mkdir(parents=True)
    (repo / "pkg" / "app.py").write_text('a = "gpt-going"\n')
    (repo / "pkg" / "build" / "app.py").write_text('a = "gpt-gone"\n')
    (repo / "top.py").write_text('a = "gpt-gone"\n')

    report = audit_source(repo / "pkg", today=TODAY)

    assert report["file_selection"] == "git"
    assert [item["path"] for item in report["references"]] == ["app.py"]


@requires_git
def test_source_audit_includes_tracked_submodule_files(tmp_path, monkeypatch):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    library = _repository(tmp_path / "library")
    (library / "client.py").write_text('a = "gpt-gone"\n')
    _git(library, "add", "client.py")
    _git(library, "commit", "-q", "-m", "initial")
    repo = _repository(tmp_path / "repo")
    _git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(library),
        "vendor/library",
    )

    report = audit_source(repo, today=TODAY)

    assert report["file_selection"] == "git"
    assert [item["path"] for item in report["references"]] == [
        "vendor/library/client.py"
    ]
    assert report["decision"] == "fail"


@requires_git
def test_source_audit_never_reads_a_symlink_that_leaves_the_audited_path(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    outside = tmp_path / "outside.py"
    outside.write_text('a = "gpt-gone"\n')
    repo = _repository(tmp_path / "repo")
    (repo / "app.py").write_text('a = "gpt-going"\n')
    (repo / "linked.py").symlink_to(outside)
    (repo / "alias.py").symlink_to(repo / "app.py")
    _git(repo, "add", ".")

    from_git = audit_source(repo, today=TODAY)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    from_walk = audit_source(repo, today=TODAY)

    assert from_git["file_selection"] == "git"
    for report in (from_git, from_walk):
        assert [item["path"] for item in report["references"]] == [
            "alias.py",
            "app.py",
        ]
        assert report["decision"] == "inconclusive"


@requires_git
def test_source_audit_walks_a_directory_that_is_not_a_git_work_tree(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    (tmp_path / ".gitignore").write_text("generated.py\n")
    (tmp_path / "generated.py").write_text('a = "gpt-5.4-mini"\n')
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "dep.js").write_text('a = "gpt-5.4-mini"\n')

    report = audit_source(tmp_path)

    assert report["file_selection"] == "filesystem"
    assert report["file_selection_reason"].startswith(
        "git could not list files: not a git repository"
    )
    assert [item["path"] for item in report["references"]] == ["generated.py"]


def test_source_audit_walks_the_directory_when_git_is_unavailable(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / "app.py").write_text('a = "gpt-5.4-mini"\n')
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "run.json").write_text('{"model": "gpt-5.4-mini"}\n')

    report = audit_source(tmp_path)

    assert report["file_selection"] == "filesystem"
    assert report["file_selection_reason"] == "git is not installed"
    assert [item["path"] for item in report["references"]] == ["app.py"]


def test_source_audit_of_a_single_file_reports_the_file_selection(tmp_path):
    source = tmp_path / "app.py"
    source.write_text('a = "gpt-5.4-mini"\n')

    report = audit_source(source)

    assert report["file_selection"] == "file"
    assert report["file_selection_reason"] is None
    assert report["files_scanned"] == 1


@requires_git
def test_source_audit_never_runs_a_command_the_audited_repository_configures(
    tmp_path, tripwire
):
    library = _repository(tmp_path / "library")
    (library / "client.py").write_text('a = "gpt-5.4-mini"\n')
    _git(library, "add", "client.py")
    _git(library, "commit", "-q", "-m", "initial")
    repo = _repository(tmp_path / "repo")
    _git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(library),
        "vendor/library",
    )
    _git(repo, "config", "core.fsmonitor", tripwire("fsmonitor"))
    _git(
        repo / "vendor" / "library",
        "config",
        "core.fsmonitor",
        tripwire("submodule-fsmonitor"),
    )

    report = audit_source(repo)

    assert report["file_selection"] == "git"
    assert [item["path"] for item in report["references"]] == [
        "vendor/library/client.py"
    ]
    assert sorted(path.name for path in tmp_path.glob("*.ran")) == []


@requires_git
def test_source_audit_lists_the_audited_repository_whatever_git_environment_is_set(
    tmp_path, monkeypatch
):
    other = _repository(tmp_path / "other")
    (other / "other.py").write_text('a = "gpt-5.4-mini"\n')
    _git(other, "add", "other.py")
    _git(other, "commit", "-q", "-m", "initial")
    repo = _repository(tmp_path / "repo")
    (repo / "app.py").write_text('a = "gpt-5.4-mini"\n')
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))

    report = audit_source(repo)

    assert report["file_selection"] == "git"
    assert [item["path"] for item in report["references"]] == ["app.py"]


@requires_git
def test_source_audit_skips_directories_only_below_the_audited_path(
    tmp_path, monkeypatch
):
    (tmp_path / "results" / "venv").mkdir(parents=True)
    repo = _repository(tmp_path / "results" / "venv" / "project")
    (repo / "app.py").write_text('a = "gpt-5.4-mini"\n')
    (repo / "results").mkdir()
    (repo / "results" / "run.json").write_text('{"model": "gpt-5.4-mini"}\n')

    from_git = audit_source(repo)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    from_walk = audit_source(repo)

    assert from_git["file_selection"] == "git"
    for report in (from_git, from_walk):
        assert report["files_scanned"] == 1
        assert [item["path"] for item in report["references"]] == ["app.py"]


@requires_git
def test_source_audit_walks_a_path_its_enclosing_repository_ignores(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    home = _repository(tmp_path / "home")
    (home / ".gitignore").write_text("*\n")
    (home / "project").mkdir()
    (home / "project" / "app.py").write_text('a = "gpt-gone"\n')

    report = audit_source(home / "project", today=TODAY)

    assert report["file_selection"] == "filesystem"
    assert report["file_selection_reason"] == (
        "the path is ignored by its enclosing git repository"
    )
    assert report["files_scanned"] == 1
    assert report["decision"] == "fail"


@requires_git
def test_source_audit_reads_an_unignored_nested_repository_like_the_walk(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    repo = _repository(tmp_path / "repo")
    (repo / "app.py").write_text('a = "gpt-going"\n')
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "initial")
    nested = _repository(repo / "nested")
    (nested / "client.py").write_text('a = "gpt-gone"\n')
    (nested / "node_modules").mkdir()
    (nested / "node_modules" / "dep.js").write_text('a = "gpt-gone"\n')
    (nested / "outside.py").symlink_to(tmp_path)

    from_git = audit_source(repo, today=TODAY)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    from_walk = audit_source(repo, today=TODAY)

    assert from_git["file_selection"] == "git"
    assert [item["path"] for item in from_git["references"]] == [
        "app.py",
        "nested/client.py",
    ]
    for key in ("files_scanned", "references", "findings", "decision"):
        assert from_git[key] == from_walk[key]


@requires_git
def test_source_audit_reports_why_git_could_not_list_files(tmp_path, monkeypatch):
    repo = _repository(tmp_path / "repo")
    (repo / "app.py").write_text('a = "gpt-5.4-mini"\n')
    global_config = tmp_path / "global.gitconfig"
    global_config.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")

    report = audit_source(repo)

    assert report["file_selection"] == "filesystem"
    assert report["file_selection_reason"].startswith(
        "git could not list files: detected dubious ownership in repository at "
    )
    assert [item["path"] for item in report["references"]] == ["app.py"]


@requires_git
@pytest.mark.parametrize(
    ("stderr", "reason"),
    [
        (
            "fatal: key sk-synthetic-secret rejected\nhint: second line\n",
            "git could not list files: key [REDACTED] rejected",
        ),
        (
            "\nerror: \x1b[31m" + "x" * 300,
            "git could not list files: error: [31m" + "x" * 108 + "…",
        ),
        ("", "git could not list files: exit status 128"),
    ],
)
def test_source_audit_reason_quotes_one_safe_line_of_git_stderr(
    tmp_path, monkeypatch, stderr, reason
):
    def failing_git(command, **kwargs):
        raise subprocess.CalledProcessError(128, command, stderr=stderr)

    monkeypatch.setattr(subprocess, "run", failing_git)
    (tmp_path / "app.py").write_text('a = "gpt-5.4-mini"\n')

    report = audit_source(tmp_path)

    assert report["file_selection"] == "filesystem"
    assert report["file_selection_reason"] == reason


@pytest.mark.parametrize("git_available", [True, False])
def test_source_audit_that_reads_no_file_is_inconclusive(
    tmp_path, monkeypatch, git_available
):
    if git_available:
        if shutil.which("git") is None:
            pytest.skip("git is not installed")
        project = _repository(tmp_path / "repo")
        (project / "README.md").write_text('model = "gpt-5.4-mini"\n')
        _git(project, "add", "README.md")
    else:
        monkeypatch.setattr(shutil, "which", lambda name: None)
        project = tmp_path
        (project / "README.md").write_text('model = "gpt-5.4-mini"\n')

    report = audit_source(project)

    assert report["files_scanned"] == 0
    assert report["references"] == []
    assert report["decision"] == "inconclusive"
    assert report["next_commands"] == []


def test_source_audit_lists_each_model_once_per_line_in_source_order(tmp_path):
    (tmp_path / "models.yaml").write_text(
        'model: gpt-5.5 # "gpt-5.5"\npair: ["claude-x", "gpt-5.5", "claude-x"]\n'
    )

    report = audit_source(tmp_path)

    assert [(item["line"], item["model"]) for item in report["references"]] == [
        (1, "gpt-5.5"),
        (2, None),
        (2, "gpt-5.5"),
    ]


def test_source_audit_of_many_references_takes_linear_time(assert_linear_time):
    # The position scan needs a clue word such as `model` in the file; the family rule
    # alone does not report `acme-1`.
    def lines(count):
        rows = (f'model = "gpt-{index}"\n' for index in range(count))
        return "".join(rows) + 'backup_model = "acme-1"\n'

    report = audit_source_text(Path("app.py"), lines(10_000))
    assert len(report["references"]) == 10_001
    assert_linear_time(
        lambda text: audit_source_text(Path("app.py"), text), lines, 10_000
    )


def test_source_audit_counts_only_files_it_could_read(tmp_path, monkeypatch):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / "models.json").write_text('{"model": "gpt-gone"}\n', encoding="utf-16")

    only_unreadable = audit_source(tmp_path, today=TODAY)
    (tmp_path / "app.py").write_text('a = "gpt-going"\n')
    mixed = audit_source(tmp_path, today=TODAY)

    assert only_unreadable["files_scanned"] == 0
    assert only_unreadable["files_unreadable"] == 1
    assert only_unreadable["decision"] == "inconclusive"
    assert mixed["files_scanned"] == 1
    assert mixed["files_unreadable"] == 1
    assert [item["path"] for item in mixed["references"]] == ["app.py"]


def test_source_audit_reports_a_name_that_is_not_utf8_as_utf8_text(
    tmp_path, monkeypatch, non_utf8_file_names
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    project = tmp_path / os.fsdecode(b"pro\xfeject")
    project.mkdir()
    (project / os.fsdecode(b"bad\xff.py")).write_text('q = "gpt-4o"\n')

    report = audit_source(project, today=TODAY)

    assert report["root"].endswith("pro\\xfeject")
    assert [item["path"] for item in report["references"]] == ["bad\\xff.py"]
    # A lone surrogate cannot be encoded, so this fails on any escaped byte.
    json.dumps(report, ensure_ascii=False).encode("utf-8")


@requires_git
def test_source_audit_applies_gitignore_beside_a_name_that_is_not_utf8(
    tmp_path, non_utf8_file_names
):
    repo = _repository(tmp_path / "repo")
    (repo / ".gitignore").write_text("data/\n")
    (repo / "data").mkdir()
    (repo / "data" / "ignored.py").write_text('m = "gpt-3.5-turbo-0301"\n')
    (repo / os.fsdecode(b"n\xffame.txt")).write_text("notes\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")
    (repo / os.fsdecode(b"n\xfeew.py")).write_text('m = "gpt-5.5"\n')

    report = audit_source(repo, today=TODAY)

    assert report["file_selection"] == "git"
    assert report["file_selection_reason"] is None
    assert [item["path"] for item in report["references"]] == ["n\\xfeew.py"]
    assert report["decision"] == "none"


def test_source_audit_counts_a_file_it_may_not_read_and_audits_the_rest(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    locked = tmp_path / "locked.py"
    locked.write_text('a = "gpt-gone"\n')
    locked.chmod(0)
    try:
        try:
            locked.read_bytes()
        except PermissionError:
            pass
        else:
            pytest.skip("file permissions do not block reads here, as for root")
        only_locked = audit_source(tmp_path, today=TODAY)
        (tmp_path / "app.py").write_text('b = "gpt-going"\n')
        mixed = audit_source(tmp_path, today=TODAY)
    finally:
        locked.chmod(0o600)

    assert only_locked["files_scanned"] == 0
    assert only_locked["files_unreadable"] == 1
    assert only_locked["decision"] == "inconclusive"
    assert mixed["files_scanned"] == 1
    assert mixed["files_unreadable"] == 1
    assert [item["model"] for item in mixed["references"]] == ["gpt-going"]


@pytest.mark.parametrize("name", ["app.js", "app.ts", "app.tsx", "app.mjs", "app.cjs"])
def test_backtick_model_literal_is_reported_in_js_and_ts(tmp_path, name):
    (tmp_path / name).write_text("const m = `gpt-5.4-mini`;\n")

    report = audit_source(tmp_path)

    assert [(item["line"], item["model"]) for item in report["references"]] == [
        (1, "gpt-5.4-mini")
    ]


def test_backtick_template_with_interpolation_is_not_reported(tmp_path):
    (tmp_path / "app.ts").write_text(
        "const m = `gpt-${size}`;\nconst n = `gpt-5 mini`;\n"
    )

    assert audit_source(tmp_path)["references"] == []


def test_backtick_in_python_is_not_reported(tmp_path):
    (tmp_path / "app.py").write_text('"""Use ``gpt-4o`` or `gpt-4o`."""\n')

    assert audit_source(tmp_path)["references"] == []


def test_source_audit_reports_minimax_m2_5_as_retired():
    report = audit_source_text(
        Path("app.py"), 'model = "MiniMax-M2.5"\n', today=date(2026, 12, 2)
    )

    reference = report["references"][0]
    assert reference["provider"] == "minimax"
    assert reference["retirement"]["status"] == "retired"
    assert report["decision"] == "fail"


def test_source_audit_reports_dated_mistral_large_as_retired():
    report = audit_source_text(
        Path("app.py"), 'model = "mistral-large-2411"\n', today=date(2026, 12, 2)
    )

    reference = report["references"][0]
    assert reference["provider"] == "mistral"
    assert reference["retirement"]["status"] == "retired"


def test_source_audit_reads_codestral_ids_at_a_model_position():
    report = audit_source_text(
        Path("app.py"), 'model = "codestral-2508"\n', today=date(2026, 12, 2)
    )

    assert [item["provider"] for item in report["references"]] == ["mistral"]


def test_source_audit_reports_minimax_m2_1_as_retired_without_a_date():
    report = audit_source_text(
        Path("app.py"), 'model = "MiniMax-M2.1"\n', today=date(2026, 12, 2)
    )

    retirement = report["references"][0]["retirement"]
    assert retirement["status"] == "retired"
    assert "retirement_date" not in retirement


def test_source_audit_reads_the_m2_her_id_at_a_model_position():
    report = audit_source_text(
        Path("app.py"), 'model = "M2-her"\n', today=date(2026, 12, 2)
    )

    assert [item["retirement"]["status"] for item in report["references"]] == [
        "retired"
    ]


def _python_calls(blocks):
    block = (
        "def ask_{n}(client, prompt):\n"
        '    params = {{"max_tokens": 10, "temperature": 0, "tag": "t-{n}"}}\n'
        '    return client.messages.create(model="claude-sonnet-4-5", **params)\n'
    )
    return "import anthropic\n" + "".join(block.format(n=n) for n in range(blocks))


def _escaped_quotes(head):
    return lambda pairs: head + '\\"' * pairs


@pytest.mark.parametrize(
    ("name", "build"),
    [
        ("app.py", _python_calls),
        ("data.json", _escaped_quotes("model: ")),
        ("data.toml", _escaped_quotes("model = ")),
        ("data.yaml", _escaped_quotes("model: ")),
        ("app.js", lambda count: "model: [(" * count),
        ("app.ts", lambda count: "const models = [f(), " * count + "]" * count),
        ("open.js", lambda count: "models = [f /*\n" * count),
        ("deep.js", lambda count: "models = [f((a)(a)(a)(a)(a)\n" * count),
        ("slashes.js", lambda count: "models = [f(" + "// " * count),
        ("notes.js", lambda count: "models = [f(\n" + "// a\n" * count),
    ],
    ids=[
        "python",
        "json",
        "toml",
        "yaml",
        "javascript",
        "typescript",
        "comments",
        "deep",
        "slashes-on-a-line",
        "comment-lines",
    ],
)
def test_scan_time_grows_linearly(tmp_path, assert_linear_time, name, build):
    def scan(text):
        (tmp_path / name).write_text(text, encoding="utf-8")
        audit_source(tmp_path, date(2026, 12, 25))

    assert_linear_time(scan, build, 2_000 if name == "app.py" else 12_000, times=5.5)


@pytest.mark.parametrize("enabled", [True, False])
def test_a_scan_leaves_the_garbage_collector_as_it_was(tmp_path, enabled):
    was = gc.isenabled()
    (gc.enable if enabled else gc.disable)()
    try:
        with pytest.raises(ValueError):
            audit_source(tmp_path / "missing")
        audit_source(tmp_path)

        assert gc.isenabled() is enabled
    finally:
        (gc.enable if was else gc.disable)()


def _calls_per_line(tmp_path, count_calls, name, text):
    (tmp_path / name).write_text(text, encoding="utf-8")
    audit_source(tmp_path, today=TODAY)  # imports and caches are not counted

    calls = count_calls(lambda: audit_source(tmp_path, today=TODAY))

    return calls / text.count("\n")


def test_a_python_file_takes_few_calls_per_line(tmp_path, count_calls):
    block = (
        "def ask_{n}(client, prompt):\n"
        '    params = {{"max_tokens": 10, "temperature": 0, "tag": "t-{n}"}}\n'
        "    return client.items.create(name=prompt, size={n}, **params)\n"
    )
    text = "import anthropic\nmodel = 'gpt-4o'\n"
    text += "".join(block.format(n=n) for n in range(300))

    assert _calls_per_line(tmp_path, count_calls, "a.py", text) < 100


def test_a_scan_runs_no_garbage_collection(tmp_path):
    (tmp_path / "app.py").write_text(_python_calls(50), encoding="utf-8")
    collections = []

    def seen(phase, info):
        collections.append(phase)

    threshold = gc.get_threshold()
    gc.collect()  # what is pending from before the scan is not its doing
    gc.callbacks.append(seen)
    gc.set_threshold(200)
    try:
        audit_source(tmp_path, today=TODAY)
    finally:
        gc.set_threshold(*threshold)
        gc.callbacks.remove(seen)

    # One may run where the collector is turned on again, after the scan.
    assert collections.count("start") <= 1


def test_a_scan_does_not_keep_file_texts(tmp_path):
    text = "# " + "x" * 500_000 + "\n"
    for number in range(30):
        (tmp_path / f"part_{number}.py").write_text(text, encoding="utf-8")
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        audit = audit_source(tmp_path, today=TODAY)
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()

    assert audit["files_scanned"] == 30
    assert peak < 10 * len(text), f"{peak / len(text):.1f} files held at once"


_ASKS_WITH_A_CONSTANT = (
    "import anthropic\nTEMP = 0\nclient = anthropic.Anthropic()\n"
    "def ask():\n"
    "    client.messages.create(model='claude-sonnet-5-6', temperature=TEMP)\n"
)


@pytest.mark.parametrize("second", [None, "def (:\n"], ids=["gone", "broken"])
def test_a_file_lost_before_the_second_read_keeps_its_calls(
    tmp_path, monkeypatch, second
):
    (tmp_path / "app.py").write_text(_ASKS_WITH_A_CONSTANT, encoding="utf-8")
    (tmp_path / "set.py").write_text("import app\napp.TEMP = 1\n", encoding="utf-8")
    read = Path.read_text
    reads = []

    def once(path, *args, **kwargs):
        if path.name == "app.py":
            reads.append(path)
            if len(reads) > 1:
                if second is None:
                    raise FileNotFoundError(path)
                return _ASKS_WITH_A_CONSTANT + second
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", once)

    audit = audit_source(tmp_path, today=TODAY)

    assert len(reads) > 1
    assert [(site["path"], site["line"]) for site in audit["call_sites"]] == [
        ("app.py", 5)
    ]


def test_files_shown_under_one_name_keep_their_own_calls(tmp_path, non_utf8_file_names):
    for name in (os.fsdecode(b"a\xff.py"), "a\\xff.py"):
        (tmp_path / name).write_text(_ASKS_WITH_A_CONSTANT, encoding="utf-8")

    audit = audit_source(tmp_path, today=TODAY)

    assert [site["path"] for site in audit["call_sites"]] == ["a\\xff.py"] * 2


# Built from parts, so the secret scan stays clean.
_KEY_NAME = "sk-" + "abcdefghijklmnop123"
_EVERY_LIST = (
    "import anthropic\n"
    'client.messages.create(model="claude-3-opus", messages=[], temperature=0)\n'
    'model = f"gpt-{tier}"\n'
)
_LISTS = ("references", "findings", "unresolved", "call_sites")


def _audit_cli(monkeypatch, capsys, source, *flags):
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(source), *flags]
    )
    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code
    return code, capsys.readouterr().out


def _audited_folder(root, folder):
    (root / folder).mkdir(parents=True)
    (root / folder / "app.py").write_text(_EVERY_LIST)
    return root


@pytest.mark.parametrize("flags", [("--all",), ("--json",)], ids=["text", "json"])
def test_audit_source_masks_a_credential_shaped_path(
    tmp_path, monkeypatch, capsys, flags
):
    root = _audited_folder(tmp_path / _KEY_NAME, _KEY_NAME)

    _, out = _audit_cli(monkeypatch, capsys, root, *flags)

    assert _KEY_NAME not in out
    assert "[REDACTED]/app.py" in out
    if flags == ("--json",):
        audit = json.loads(out)
        assert audit["root"] == str(tmp_path / "[REDACTED]")
        for name in _LISTS:
            assert {item["path"] for item in audit[name]} == {"[REDACTED]/app.py"}


@pytest.mark.parametrize("flags", [("--all",), ("--json",)], ids=["text", "json"])
def test_audit_source_masks_a_credential_shaped_single_file(
    tmp_path, monkeypatch, capsys, flags
):
    source = tmp_path / (_KEY_NAME + ".py")
    source.write_text(_EVERY_LIST)

    _, out = _audit_cli(monkeypatch, capsys, source, *flags)

    assert _KEY_NAME not in out
    assert "[REDACTED]" in out


@pytest.mark.parametrize("flags", [("--ci",), ("--ci", "--fail-on-call-sites")])
def test_audit_source_exit_code_is_the_same_for_a_masked_path(
    tmp_path, monkeypatch, capsys, flags
):
    codes = [
        _audit_cli(
            monkeypatch,
            capsys,
            _audited_folder(tmp_path / str(index), folder),
            *flags,
        )[0]
        for index, folder in enumerate(("src", _KEY_NAME))
    ]

    assert codes[0] == codes[1] != 0


def test_audit_source_shows_a_locale_path_as_before(tmp_path, monkeypatch, capsys):
    root = _audited_folder(tmp_path, "locales/sk-SK")

    _, out = _audit_cli(monkeypatch, capsys, root, "--json")

    assert {item["path"] for item in json.loads(out)["references"]} == {
        "locales/sk-SK/app.py"
    }


def test_a_path_is_masked_once_for_all_its_references(tmp_path, monkeypatch, capsys):
    (tmp_path / "app.py").write_text(_EVERY_LIST * 5)
    masked = []

    def seen(text):
        masked.append(text)
        return text

    monkeypatch.setattr(audit_command, "redact_except_locales", seen)

    _, out = _audit_cli(monkeypatch, capsys, tmp_path, "--json")

    assert len(json.loads(out)["references"]) > 1
    assert sorted(masked) == sorted([str(tmp_path), "app.py"])


@pytest.mark.parametrize(
    ("recorded", "status"), [("retired", "retired"), ("deprecated", "retiring")]
)
def test_a_priced_model_that_is_going_away_is_a_finding(
    tmp_path, monkeypatch, recorded, status
):
    row = {
        "status": recorded,
        "date": "2027-06-01",
        "as_of": TODAY.isoformat(),
        "source_url": "https://example.com/models",
    }
    monkeypatch.setitem(retirements.PUBLIC_RETIREMENTS, ("openai", "gpt-5.4-mini"), row)
    (tmp_path / "app.py").write_text('model = "gpt-5.4-mini"\n')

    report = audit_source(tmp_path, today=TODAY)

    (reference,) = report["references"]
    assert reference["status"] == "pricing_known"
    assert reference["retirement"]["status"] == status
    assert report["findings"] == [reference]


def test_git_paths_outside_the_folder_are_not_read(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "app.py").write_text('model = "gpt-5.4-mini"\n')
    (tmp_path / "outside.py").write_text('model = "gpt-5.4-mini"\n')
    listed = f"app.py\0../outside.py\0{tmp_path / 'outside.py'}\0"

    def run_git(path, *arguments, **kwargs):
        output = listed if "--cached" in arguments else ""
        if "--show-prefix" in arguments:
            output = "\n"
        return subprocess.CompletedProcess(arguments, 0, output, "")

    monkeypatch.setattr("llm_preflight.scan.files.run_git", run_git)

    report = audit_source(root, today=TODAY)

    assert [item["path"] for item in report["references"]] == ["app.py"]


def test_each_folder_is_resolved_once(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    for number in range(50):
        (tmp_path / f"f{number}.py").write_text("x = 1\n")
    resolved = []
    original = Path.resolve

    def counted(path, *args, **kwargs):
        resolved.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counted)

    files = project_files(tmp_path)[0]

    assert len(files) == 50
    assert len(resolved) < 5


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_linked_files_are_selected_by_where_they_lead(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    for folder in (root / "kept", root / "moved_in", root / "moved_out", outside):
        folder.mkdir(parents=True)
    (outside / "o.py").write_text("x = 1\n")
    for name in ("kept", "moved_in", "moved_out"):
        (root / name / f"{name}.py").write_text("x = 1\n")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    # Git still lists what it tracks below a folder that is now a link.
    (root / "moved_in").rename(root / "target")
    (root / "moved_in").symlink_to(root / "target")
    (root / "moved_out").rename(outside / "moved_out")
    (root / "moved_out").symlink_to(outside / "moved_out")
    (root / "in.py").symlink_to(root / "kept" / "kept.py")
    (root / "out.py").symlink_to(outside / "o.py")

    files = project_files(root.resolve())[0]

    assert sorted(path.relative_to(root.resolve()).as_posix() for path in files) == [
        "in.py",
        "kept/kept.py",
        "moved_in/moved_in.py",
        "target/moved_in.py",
    ]


def test_a_file_in_a_folder_that_may_not_be_entered_is_selected(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "a.py").write_text("x = 1\n")
    locked.chmod(0o400)  # names can be listed, files cannot be reached
    try:
        files = project_files(tmp_path)[0]
    finally:
        locked.chmod(0o700)

    assert [path.name for path in files] == ["a.py"]
