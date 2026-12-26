"""Source audit, change plan and models data: nothing hidden, mislocated or crashed."""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest

from llm_preflight import cli, git, mcp_schema, model_data, reporting, retirement_pr
from llm_preflight.change_plan import git_change_plan
from llm_preflight.scan.audit import audit_source, scan_source

TODAY = date(2026, 12, 24)
# A retired bundled ID that no family prefix finds: only its position reads it.
KNOWN = "codestral-2405"
UNKNOWN = "zz-Zx9qLw7-private"  # pragma: allowlist secret


def _found(tmp_path, name, text):
    (tmp_path / name).write_text(text, encoding="utf-8")
    return audit_source(tmp_path, today=TODAY)


def _models(report):
    return [item["model"] for item in report["references"]]


BESIDE_A_SECRET_NAME = {
    "get default": ("a.py", 'create(model=os.getenv("API_KEY", "{}"))\n'),
    "keyword default": ("a.py", 'model = os.getenv("API_KEY", default="{}")\n'),
    "or after get": ("a.py", 'model = os.getenv("API_KEY") or "{}"\n'),
    "or after index": ("a.py", 'model = os.environ["API_KEY"] or "{}"\n'),
    "mapping get": ("a.py", 'model = cfg.get("api_key", "{}")\n'),
    "script or": ("a.js", 'const model = process.env.API_KEY || "{}"\n'),
    "script nullish": ("a.ts", 'const model = process.env.API_KEY ?? "{}"\n'),
}


@pytest.mark.parametrize("case", sorted(BESIDE_A_SECRET_NAME))
def test_known_model_beside_secret_name_is_found(tmp_path, case):
    name, line = BESIDE_A_SECRET_NAME[case]

    report = _found(tmp_path, name, line.format(KNOWN))

    assert _models(report) == [KNOWN]
    assert report["decision"] == "fail"


@pytest.mark.parametrize("case", sorted(BESIDE_A_SECRET_NAME))
def test_unknown_text_beside_secret_name_stays_silent_and_unprinted(tmp_path, case):
    name, line = BESIDE_A_SECRET_NAME[case]

    report = _found(tmp_path, name, line.format(UNKNOWN))

    assert report["references"] == []
    assert UNKNOWN not in json.dumps(report)


def _locked_out(tmp_path, source):
    """A readable file beside one the audit cannot read."""
    (tmp_path / "app.py").write_text(source, encoding="utf-8")
    (tmp_path / "other.py").write_text('m = "gpt-4o"\n', encoding="utf-16")


def _exit(monkeypatch, capsys, *arguments):
    monkeypatch.setattr("sys.argv", ["llm-preflight", *arguments])
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code, capsys.readouterr().out
    return 0, capsys.readouterr().out


@pytest.mark.parametrize(
    "source", ['m = "gpt-5.5"\n', "x = 1\n"], ids=["pass", "no reference"]
)
def test_unreadable_file_makes_the_audit_inconclusive(
    tmp_path, monkeypatch, capsys, source
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    _locked_out(tmp_path, source)

    code, text = _exit(monkeypatch, capsys, "--audit-source", str(tmp_path), "--ci")

    assert audit_source(tmp_path, today=TODAY)["decision"] == "inconclusive"
    assert code == 3
    assert "Exit 3 (--ci): 1 selected file or folder could not be read" in text


def test_unreadable_file_leaves_a_retired_model_failing(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    _locked_out(tmp_path, f'model = "{KNOWN}"\n')

    assert audit_source(tmp_path, today=TODAY)["decision"] == "fail"


def test_stale_row_warning_does_not_clear_an_unreadable_file(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr("llm_preflight.retirements.today_utc", lambda: date(2027, 6, 1))
    _locked_out(tmp_path, 'm = "gpt-5.5"\n')

    code, _ = _exit(monkeypatch, capsys, "--audit-source", str(tmp_path), "--ci")

    assert code == 3


@pytest.mark.parametrize(
    ("name", "text", "model"),
    [
        (
            "a.py",
            'x = ["models/gemini-2.5-flash"]\n',
            "models/gemini-2.5-flash",
        ),
        ("a.ts", "const x = `models/gemini-2.5-flash`\n", "models/gemini-2.5-flash"),
        ("a.py", 'x = "claude-3-haiku@20240307"\n', "claude-3-haiku"),
        ("a.py", 'model = "claude-sonnet-4-5@20250929"\n', "claude-sonnet-4-5"),
        ("a.json", '{"model": "claude-3-haiku@20240307"}\n', "claude-3-haiku"),
        ("a.ts", "const x = `claude-3-haiku@20240307`\n", "claude-3-haiku"),
    ],
)
def test_prefixed_and_dated_ids_are_recognised(tmp_path, name, text, model):
    report = _found(tmp_path, name, text)

    assert _models(report) == [model]
    # Vertex AI dates its own `@` IDs, so those are never a `fail`.
    assert report["decision"] == ("inconclusive" if "@" in text else "fail")


def test_retirement_pr_leaves_a_dated_suffix_id_alone(tmp_path):
    source = 'model = "claude-3-haiku@20240307"\n'
    (tmp_path / "a.py").write_text(source, encoding="utf-8")

    swaps, skipped = retirement_pr.collect_swaps(tmp_path.resolve(), TODAY, set())

    assert swaps == []
    assert [item["reason"] for item in skipped] == ["alias_unmapped"]
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == source


@pytest.mark.parametrize("separator", ["\f", "\v", "\x1c", "\x85", "\u2028"])
def test_only_newlines_count_as_lines(tmp_path, separator):
    source = (
        f"import anthropic\n# a{separator}b\n"
        'client.messages.create(model="claude-3-haiku-20240307")\n'
    )
    (tmp_path / "a.py").write_text(source, encoding="utf-8")

    audit, calls = scan_source(tmp_path, today=TODAY)

    assert [item["line"] for item in audit["references"]] == [3]
    assert [call.model_line() for call in calls] == [3]


def _git(workspace, *args):
    subprocess.run(["git", *args], cwd=workspace, check=True, capture_output=True)


def _repository(path):
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "Test User")
    return path


requires_git = pytest.mark.skipif(
    shutil.which("git") is None, reason="git is not installed"
)


@requires_git
def test_change_plan_counts_contract_lines_by_newlines(tmp_path):
    repo = _repository(tmp_path / "repo")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "initial")
    (repo / "a.py").write_text("# a\fb\nprompt = x\n", encoding="utf-8")

    plan = git_change_plan(repo)

    assert [item["line"] for item in plan["triggers"]] == [2]


@requires_git
def test_change_plan_lists_a_removed_submodule_as_unreadable(tmp_path):
    library = _repository(tmp_path / "library")
    (library / "lib.py").write_text("x = 1\n", encoding="utf-8")
    _git(library, "add", ".")
    _git(library, "commit", "-q", "-m", "library")
    repo = _repository(tmp_path / "repo")
    _git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(library),
        "vendored",
    )
    _git(repo, "commit", "-q", "-m", "initial")
    _git(repo, "rm", "-q", "vendored")

    plan = git_change_plan(repo)

    assert plan["unreadable_files"] == ["vendored"]
    assert plan["plan_incomplete"] is True


def _forced_by(name):
    rule = {"match": "reads_first_block", "arguments": ["thinking.type"]}
    rule.update({"message": "m", "fix": "f", "forced_by": name})
    other = {"match": "arguments_together", "arguments": ["a", "b"]}
    other.update({"message": "m", "fix": "f"})
    rules = {"openai": {"responses": {"r": rule, "together": other}}}
    return json.dumps({"schema_version": 1, "call_rules": rules})


@pytest.mark.parametrize("name", ["missing", "together", "r"])
def test_forced_by_must_name_an_argument_values_rule(name):
    with pytest.raises(ValueError, match="forced_by must name an argument_values"):
        model_data.parse_document(_forced_by(name), TODAY)


def test_forced_by_may_name_a_bundled_rule():
    rule = {
        "match": "reads_first_block",
        "arguments": ["thinking.type"],
        "message": "m",
        "fix": "f",
        "forced_by": "forced_tool_choice",
    }
    rules = {"anthropic": {"messages": {"mine": rule}}}

    model_data.parse_document(
        json.dumps({"schema_version": 1, "call_rules": rules}), TODAY
    )


@requires_git
def test_a_file_in_a_directory_it_may_not_search_is_unreadable(tmp_path):
    repo = _repository(tmp_path / "repo")
    locked = repo / "locked"
    locked.mkdir()
    (locked / "a.py").write_text('m = "gpt-5.5"\n', encoding="utf-8")
    (repo / "b.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    locked.chmod(0o600)
    try:
        if os.access(locked / "a.py", os.R_OK):
            pytest.skip("directory permissions do not block reads here, as for root")
        report = audit_source(repo, today=TODAY)
    finally:
        locked.chmod(0o700)

    assert report["files_unreadable"] == 1
    assert report["decision"] == "inconclusive"


def test_a_name_bound_to_a_dated_id_is_not_also_counted(tmp_path):
    source = 'CLAUDE = "claude-3-haiku@20240307"\ncreate(model=CLAUDE)\n'

    report = _found(tmp_path, "a.py", source)

    assert _models(report) == ["claude-3-haiku"]
    assert report["coverage"]["runtime_built"] == 0


def test_a_file_whose_status_cannot_be_read_is_unreadable(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / "bad.py").write_text('m = "gpt-5.5"\n', encoding="utf-8")
    for method in ("stat", "read_text"):
        real = getattr(Path, method)

        def failing(self, *args, real=real, **kwargs):
            if self.name == "bad.py":
                raise OSError(errno.EIO, "I/O error")
            return real(self, *args, **kwargs)

        monkeypatch.setattr(Path, method, failing)

    report = audit_source(tmp_path, today=TODAY)

    assert report["files_unreadable"] == 1
    assert report["decision"] == "inconclusive"


def test_a_symlink_loop_is_unreadable(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / "loop.py").symlink_to("loop.py")

    report = audit_source(tmp_path, today=TODAY)

    assert report["files_unreadable"] == 1
    assert report["decision"] == "inconclusive"


def _unlistable(folder):
    folder.mkdir(parents=True)
    (folder / "hidden.py").write_text('m = "gpt-5.5"\n', encoding="utf-8")
    folder.chmod(0)
    if os.access(folder, os.R_OK):
        folder.chmod(0o700)
        pytest.skip("directory permissions do not block reads here, as for root")
    return folder


@pytest.mark.parametrize(
    "selection", ["filesystem", pytest.param("git", marks=requires_git)]
)
def test_a_folder_that_cannot_be_listed_is_unreadable(
    tmp_path, monkeypatch, capsys, selection
):
    root = tmp_path / "project"
    if selection == "git":
        _repository(root)
    else:
        monkeypatch.setattr(shutil, "which", lambda name: None)
        root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    locked = _unlistable(root / "locked")
    try:
        report = audit_source(root, today=TODAY)
        code, text = _exit(monkeypatch, capsys, "--audit-source", str(root), "--ci")
    finally:
        locked.chmod(0o700)

    assert report["file_selection"] == selection
    assert report["files_scanned"] == 1
    assert report["files_unreadable"] == 1
    assert report["decision"] == "inconclusive"
    assert code == 3
    assert "Not audited: 1 file or folder that could not be" in text


def test_a_skipped_folder_that_cannot_be_listed_is_not_counted(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    locked = _unlistable(tmp_path / "node_modules")
    try:
        report = audit_source(tmp_path, today=TODAY)
    finally:
        locked.chmod(0o700)

    assert report["files_unreadable"] == 0


@requires_git
def test_a_git_warning_about_something_else_leaves_the_audit_alone(tmp_path):
    repo = _repository(tmp_path / "repo")
    (repo / "a.py").write_text('m = "gpt-5.5"\n', encoding="utf-8")
    (repo / "b.py").write_text("x = 1\n", encoding="utf-8")
    ignore = tmp_path / "ignore"
    ignore.write_text("*.log\n", encoding="utf-8")
    ignore.chmod(0)
    if os.access(ignore, os.R_OK):
        pytest.skip("file permissions do not block reads here, as for root")
    _git(repo, "config", "core.excludesFile", str(ignore))

    report = audit_source(repo, today=TODAY)

    assert report["file_selection"] == "git"
    assert report["files_scanned"] == 2
    assert report["files_unreadable"] == 0
    assert report["decision"] == "none"


@requires_git
def test_the_listing_asks_git_for_untranslated_warnings(tmp_path, monkeypatch):
    repo = _repository(tmp_path / "repo")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    asked = []
    real = subprocess.run

    def recording(command, **kwargs):
        if "--others" in command:
            asked.append(kwargs["env"]["LC_ALL"])
        return real(command, **kwargs)

    monkeypatch.setattr(git.subprocess, "run", recording)

    audit_source(repo, today=TODAY)

    assert asked == ["C"]


@requires_git
def test_a_skipped_folder_git_cannot_list_is_not_counted(tmp_path):
    repo = _repository(tmp_path / "repo")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    locked = _unlistable(repo / "node_modules")
    try:
        report = audit_source(repo, today=TODAY)
    finally:
        locked.chmod(0o700)

    assert report["file_selection"] == "git"
    assert report["files_unreadable"] == 0


@pytest.mark.parametrize(
    ("name", "limit"),
    [("big.py", 2 * 1024 * 1024), ("big.json", 16 * 1024 * 1024)],
)
def test_large_file_is_not_read(tmp_path, name, limit):
    (tmp_path / name).write_text(" " * limit, encoding="utf-8")
    (tmp_path / "app.py").write_text('model = "gpt-5.4-mini"\n', encoding="utf-8")

    at_the_limit = audit_source(tmp_path, today=TODAY)
    (tmp_path / name).write_text(" " * (limit + 1), encoding="utf-8")
    over = audit_source(tmp_path, today=TODAY)

    assert at_the_limit["files_unreadable"] == 0
    assert (over["files_scanned"], over["files_unreadable"]) == (1, 1)
    assert over["decision"] == "inconclusive"
    assert reporting.audit_exit_code(over, False) == 3


def test_only_an_oversized_file_is_explained_by_the_size_limit(tmp_path):
    (tmp_path / "big.py").write_text(" " * (2 * 1024 * 1024 + 1), encoding="utf-8")

    first = reporting.format_audit_source(audit_source(tmp_path, today=TODAY))
    (described,) = [
        tool["outputSchema"]
        for tool in mcp_schema.tools()
        if "files_unreadable" in tool.get("outputSchema", {}).get("properties", {})
    ]

    assert "within the size limit" in first.splitlines()[0]
    assert "over the size limit" in described["description"]
