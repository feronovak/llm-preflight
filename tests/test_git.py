import subprocess

import pytest

from llm_preflight.git import run_git


def _git(workspace, *args):
    return subprocess.run(
        ["git", *args], cwd=workspace, check=True, text=True, capture_output=True
    )


def _changed_repository(workspace):
    workspace.mkdir()
    _git(workspace, "init", "-q")
    _git(workspace, "config", "user.email", "test@example.invalid")
    _git(workspace, "config", "user.name", "Test User")
    (workspace / ".gitattributes").write_text("f.txt diff=evil\n")
    (workspace / "f.txt").write_text("one\n")
    _git(workspace, "add", ".")
    _git(workspace, "commit", "-q", "-m", "initial")
    (workspace / "f.txt").write_text("two\n")
    _git(workspace, "commit", "-q", "-am", "change")
    (workspace / "f.txt").write_text("three\n")
    return workspace


@pytest.mark.parametrize(
    "setting", ["diff.evil.textconv", "diff.evil.command", "diff.external"]
)
@pytest.mark.parametrize("arguments", [("diff",), ("show", "HEAD"), ("log", "-p")])
def test_run_git_never_runs_a_configured_diff_command(
    tmp_path, tripwire, setting, arguments
):
    repo = _changed_repository(tmp_path / "repo")
    _git(repo, "config", setting, tripwire("diff", passthrough=True))

    run_git(repo, *arguments)

    assert list(tmp_path.glob("*.ran")) == []


@pytest.mark.parametrize(
    ("arguments", "lines"),
    [
        (("diff",), ["-two", "+three"]),
        (("show", "HEAD"), ["-one", "+two"]),
        (("log", "-p", "-1"), ["-one", "+two"]),
    ],
)
def test_run_git_still_prints_the_raw_patch(tmp_path, tripwire, arguments, lines):
    repo = _changed_repository(tmp_path / "repo")
    _git(repo, "config", "diff.evil.textconv", tripwire("diff", passthrough=True))

    output = run_git(repo, *arguments).stdout.splitlines()

    assert all(line in output for line in lines)


@pytest.mark.parametrize(
    "arguments",
    [
        (),
        ("-p",),
        ("range-diff", "HEAD~1", "HEAD", "HEAD"),
        ("blame", "f.txt"),
        ("diff", "--textconv"),
        ("show", "HEAD", "--ext-diff"),
    ],
)
def test_run_git_refuses_arguments_that_could_run_a_driver(
    tmp_path, tripwire, arguments
):
    repo = _changed_repository(tmp_path / "repo")
    _git(repo, "config", "diff.evil.textconv", tripwire("diff", passthrough=True))

    with pytest.raises(ValueError, match="does not accept"):
        run_git(repo, *arguments)

    assert list(tmp_path.glob("*.ran")) == []


@pytest.mark.parametrize(
    "arguments",
    [
        ("diff", "--name-only", "-z", "HEAD", "--"),
        ("diff", "--cached", "--name-only"),
        ("show", ":0:f.txt"),
        ("ls-files", "-z"),
    ],
)
def test_run_git_names_only_output_matches_plain_git(tmp_path, tripwire, arguments):
    repo = _changed_repository(tmp_path / "repo")
    _git(repo, "config", "diff.evil.textconv", tripwire("diff", passthrough=True))

    expected = _git(repo, "-c", "diff.evil.textconv=cat", *arguments).stdout

    assert run_git(repo, *arguments).stdout == expected
