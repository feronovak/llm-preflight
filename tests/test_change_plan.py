import copy
import json
import os
import stat
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from llm_preflight import change_plan as change_plan_module
from llm_preflight import cli, mcp
from llm_preflight.approval import (
    create_approval_receipt,
    verify_approval_receipt,
    write_approval_receipt,
)
from llm_preflight.change_plan import git_change_plan
from llm_preflight.plan import (
    dry_run_output,
    dry_run_plan,
)
from llm_preflight.redaction import redact_secrets


def _git(workspace, *args):
    return subprocess.run(
        ["git", *args], cwd=workspace, check=True, text=True, capture_output=True
    )


def test_git_change_plan_reports_changed_literal_models_without_network_access(
    tmp_path,
):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "Test User")
    app = tmp_path / "app.py"
    app.write_text('model = "gpt-5.4-mini"\n')
    _git(tmp_path, "add", "app.py")
    _git(tmp_path, "commit", "-m", "initial")
    app.write_text('model = "gpt-5.5"\n')

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["schema_version"] == 1
    assert plan["network_accessed"] is False
    assert plan["paid_work_authorized"] is False
    assert plan["reference"] == "HEAD"
    assert plan["changed_files"] == ["app.py"]
    assert plan["triggers"] == [
        {
            "kind": "model_id",
            "path": "app.py",
            "line": 1,
            "provider": "openai",
            "model": "gpt-5.5",
            "pricing_status": "pricing_known",
        }
    ]
    assert "dynamic model selection" in plan["notes"][0]


def test_git_change_plan_reports_backtick_model_id_in_typescript(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "Test User")
    app = tmp_path / "app.ts"
    app.write_text("const model = `gpt-5.4-mini`;\n")
    _git(tmp_path, "add", "app.ts")
    _git(tmp_path, "commit", "-m", "initial")
    app.write_text("const model = `gpt-5.5`;\n")

    plan = git_change_plan(tmp_path, "HEAD")

    assert [(t["kind"], t["path"], t["model"]) for t in plan["triggers"]] == [
        ("model_id", "app.ts", "gpt-5.5")
    ]


def test_git_change_plan_includes_untracked_contract_surface_files(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "Test User")
    tracked = tmp_path / "README.md"
    tracked.write_text("starter\n")
    _git(tmp_path, "add", "README.md")
    _git(tmp_path, "commit", "-m", "initial")
    prompt = tmp_path / "prompts.py"
    prompt.write_text('system_prompt = "Return JSON"\n')

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["changed_files"] == ["prompts.py"]
    assert plan["triggers"] == [
        {
            "kind": "contract_surface",
            "path": "prompts.py",
            "line": 1,
            "field": "system_prompt",
        }
    ]


def test_git_change_plan_reports_deleted_contract_surfaces_from_the_reference(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "Test User")
    prompt = tmp_path / "prompts.py"
    prompt.write_text('system_prompt = "Return JSON"\n')
    _git(tmp_path, "add", "prompts.py")
    _git(tmp_path, "commit", "-m", "initial")
    prompt.unlink()

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["changed_files"] == ["prompts.py"]
    assert plan["deleted_files"] == ["prompts.py"]
    assert plan["triggers"] == [
        {
            "kind": "contract_surface",
            "path": "prompts.py",
            "line": 1,
            "field": "system_prompt",
            "change": "deleted",
        }
    ]


def _repository(workspace):
    workspace.mkdir()
    _git(workspace, "init", "-q")
    _git(workspace, "config", "user.email", "test@example.invalid")
    _git(workspace, "config", "user.name", "Test User")
    return workspace


def _make_stat_dirty(path):
    """Rewrite a file with an old mtime so Git must re-read its content."""
    path.write_text(path.read_text())
    os.utime(path, (946684800, 946684800))


def test_git_change_plan_never_runs_a_command_the_repository_configures(
    tmp_path, tripwire
):
    library = _repository(tmp_path / "library")
    (library / ".gitattributes").write_text("*.py filter=tripwire\n")
    (library / "client.py").write_text('model = "gpt-5.4-mini"\n')
    _git(library, "add", ".")
    _git(library, "commit", "-q", "-m", "initial")
    repo = _repository(tmp_path / "repo")
    (repo / ".gitattributes").write_text("*.py filter=tripwire\n")
    (repo / "app.py").write_text('model = "gpt-5.4-mini"\n')
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")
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
    _git(repo, "commit", "-q", "-m", "submodule")
    submodule = repo / "vendor" / "library"
    for workspace, prefix in ((repo, ""), (submodule, "submodule-")):
        _git(workspace, "config", "core.fsmonitor", tripwire(f"{prefix}fsmonitor"))
        _git(
            workspace,
            "config",
            "filter.tripwire.clean",
            tripwire(f"{prefix}clean", passthrough=True),
        )
        _git(workspace, "config", "filter.tripwire.required", "true")
    _make_stat_dirty(repo / "app.py")
    _make_stat_dirty(submodule / "client.py")

    plan = git_change_plan(repo, "HEAD")

    assert sorted(path.name for path in tmp_path.glob("*.ran")) == []
    assert plan["deleted_files"] == []


@pytest.mark.parametrize("hook_location", ["core.hooksPath", ".git/hooks"])
def test_git_change_plan_never_runs_a_repository_hook(
    tmp_path, tripwire, monkeypatch, hook_location
):
    # A global core.hooksPath would mask the repository's own hooks directory.
    global_config = tmp_path / "global.gitconfig"
    global_config.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = _repository(tmp_path / "repo")
    (repo / "app.py").write_text('model = "gpt-5.4-mini"\n')
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "initial")
    if hook_location == "core.hooksPath":
        hooks = tmp_path / "hooks"
        hooks.mkdir()
        _git(repo, "config", "core.hooksPath", str(hooks))
    else:
        hooks = repo / ".git" / "hooks"
    hook = hooks / "post-index-change"
    hook.write_text(Path(tripwire("hook")).read_text())
    hook.chmod(0o755)
    _make_stat_dirty(repo / "app.py")

    plan = git_change_plan(repo, "HEAD")

    assert plan["changed_files"] == []
    assert list(tmp_path.glob("*.ran")) == []


def test_git_change_plan_disables_a_filter_driver_with_an_empty_name(
    tmp_path, tripwire
):
    repo = _repository(tmp_path / "repo")
    (repo / ".gitattributes").write_text("* filter=\n")
    (repo / "app.py").write_text('model = "gpt-5.4-mini"\n')
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")
    _git(repo, "config", "filter..clean", tripwire("clean", passthrough=True))
    _git(repo, "config", "filter..required", "true")
    _make_stat_dirty(repo / "app.py")

    git_change_plan(repo, "HEAD")

    assert list(tmp_path.glob("*.ran")) == []


def test_git_change_plan_refuses_a_filter_it_cannot_disable(tmp_path, tripwire):
    repo = _repository(tmp_path / "repo")
    (repo / "app.py").write_text('model = "gpt-5.4-mini"\n')
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "initial")
    _git(repo, "config", "filter.a=b.clean", tripwire("clean", passthrough=True))
    (repo / ".git" / "info" / "attributes").write_text("*.py filter=a=b\n")
    _make_stat_dirty(repo / "app.py")

    with pytest.raises(ValueError, match="filter driver"):
        git_change_plan(repo, "HEAD")

    assert list(tmp_path.glob("*.ran")) == []


def test_git_change_plan_never_runs_a_filter_and_still_lists_a_change(
    tmp_path, tripwire
):
    repo = _repository(tmp_path / "repo")
    (repo / ".gitattributes").write_text("*.py filter=tripwire\n")
    (repo / "app.py").write_text('model = "gpt-5.4-mini"\n')
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")
    _git(
        repo,
        "config",
        "filter.tripwire.clean",
        tripwire("clean", passthrough=True),
    )
    (repo / "app.py").write_text('model = "gpt-5.5"\n')

    plan = git_change_plan(repo, "HEAD")

    assert plan["changed_files"] == ["app.py"]
    assert [trigger["model"] for trigger in plan["triggers"]] == ["gpt-5.5"]
    assert list(tmp_path.glob("*.ran")) == []


def test_git_change_plan_never_fetches_a_missing_object(tmp_path, tripwire):
    origin = _repository(tmp_path / "origin")
    (origin / "app.py").write_text('model = "gpt-5.4-mini"\n')
    _git(origin, "add", "app.py")
    _git(origin, "commit", "-q", "-m", "initial")
    _git(origin, "config", "uploadpack.allowFilter", "true")
    _git(
        tmp_path,
        "-c",
        "protocol.file.allow=always",
        "clone",
        "-q",
        "--no-checkout",
        "--filter=blob:none",
        (tmp_path / "origin").as_uri(),
        "clone",
    )
    clone = tmp_path / "clone"
    _git(clone, "config", "remote.origin.url", "ssh://example.invalid/origin")
    _git(clone, "config", "core.sshCommand", tripwire("ssh"))

    with pytest.raises(ValueError):
        git_change_plan(clone, "HEAD")

    assert list(tmp_path.glob("*.ran")) == []


def test_git_change_plan_ignores_git_environment_redirection(tmp_path, monkeypatch):
    other = _repository(tmp_path / "other")
    (other / "other.py").write_text('model = "gpt-5.4-mini"\n')
    _git(other, "add", "other.py")
    _git(other, "commit", "-q", "-m", "initial")
    repo = _repository(tmp_path / "repo")
    (repo / "README.md").write_text("starter\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "initial")
    (repo / "app.py").write_text('model = "gpt-5.5"\n')
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))

    plan = git_change_plan(repo, "HEAD")

    assert plan["changed_files"] == ["app.py"]


def test_git_change_plan_reports_a_name_that_is_not_utf8_as_utf8_text(
    tmp_path, non_utf8_file_names
):
    repo = _repository(tmp_path / "repo")
    gone = repo / os.fsdecode(b"g\xffone.py")
    gone.write_text('model = "gpt-5.4-mini"\n')
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "initial")
    gone.unlink()
    (repo / os.fsdecode(b"n\xfeew.py")).write_text('model = "gpt-5.5"\n')

    plan = git_change_plan(repo, "HEAD")

    assert plan["changed_files"] == ["g\\xffone.py", "n\\xfeew.py"]
    assert plan["deleted_files"] == ["g\\xffone.py"]
    assert [(item["path"], item["model"]) for item in plan["triggers"]] == [
        ("g\\xffone.py", "gpt-5.4-mini"),
        ("n\\xfeew.py", "gpt-5.5"),
    ]
    # A lone surrogate cannot be encoded, so this fails on any escaped byte.
    json.dumps(plan, ensure_ascii=False).encode("utf-8")


def test_approval_receipt_distinguishes_plans_that_differ_after_a_secret_shaped_word():
    def plan(token, api_key="sk-synthetic-one"):
        return dry_run_plan(
            {
                "name": "checkout",
                "prompt": "Reply with ok.",
                "models": [{"provider": "mock", "model": "local", "response": "ok"}],
                "request": {
                    "temperature": 0,
                    "system_prompt": f"obey {token}",
                    "api_key": api_key,
                },
                "repetitions": 1,
                "warmups": 0,
            }
        )

    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    expires_at = "2026-11-17T00:00:00+00:00"
    first = plan("sk-alpha")
    second = plan("sk-beta")
    same_key = plan("sk-alpha", api_key="sk-synthetic-two")
    receipt = create_approval_receipt(
        first,
        note="Reviewed the bounded checkout.",
        expires_at=expires_at,
        now=now,
    )

    assert "sk-alpha" not in json.dumps(receipt)
    assert verify_approval_receipt(receipt, first, now=now)["state"] == "recorded"
    assert verify_approval_receipt(receipt, second, now=now)["state"] == "mismatch"
    assert verify_approval_receipt(receipt, same_key, now=now)["state"] == "recorded"


@pytest.mark.parametrize(
    ("field", "left", "right"),
    [
        ("model", "sk-alpha", "sk-beta"),
        ("base_url", "https://sk-alpha.example/v1", "https://sk-beta.example/v1"),
        ("response", "sk-alpha", "sk-beta"),
    ],
)
def test_approval_receipt_distinguishes_model_fields_that_differ_by_a_secret_shaped_word(
    field, left, right
):
    """The receipt hashes model id, base URL and mock response as written.

    Display redacts those strings. The prompt body is not in the plan.
    """

    def plan(token):
        model = {"provider": "mock", "model": "local", "response": "ok"}
        if field == "base_url":
            model = {
                "provider": "openai",
                "model": "gpt-4.1-mini",
                "base_url": token,
            }
        else:
            model[field] = token
        return dry_run_plan(
            {
                "name": "checkout",
                "prompt": "Reply with ok.",
                "models": [model],
                "repetitions": 1,
                "warmups": 0,
            }
        )

    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    first = plan(left)
    second = plan(right)
    receipt = create_approval_receipt(
        first,
        note="Reviewed the bounded checkout.",
        expires_at="2026-11-17T00:00:00+00:00",
        now=now,
    )

    assert first["models"][0][field] == left
    assert left not in json.dumps(redact_secrets(first))
    assert left not in json.dumps(receipt)
    assert verify_approval_receipt(receipt, first, now=now)["state"] == "recorded"
    assert verify_approval_receipt(receipt, second, now=now)["state"] == "mismatch"


def test_approval_receipt_is_bound_to_one_plan_and_expires():
    plan = {
        "benchmark": "checkout",
        "models": [{"provider": "mock", "model": "local"}],
        "possible_requests": 2,
        "maximum_estimated_cost_usd": 0.01,
    }
    now = datetime(2026, 9, 4, 12, 0, tzinfo=timezone.utc)
    receipt = create_approval_receipt(
        plan,
        note="Reviewed the bounded checkout smoke.",
        expires_at="2026-09-05T12:00:00+00:00",
        now=now,
    )

    assert receipt["schema_version"] == 1
    assert receipt["recorded_human_approval"] is True
    assert receipt["authorizes_paid_run"] is False
    assert receipt["bounds"] == {
        "possible_requests": 2,
        "maximum_estimated_cost_usd": 0.01,
    }
    assert verify_approval_receipt(receipt, plan, now=now) == {
        "ok": True,
        "state": "recorded",
        "reason": "receipt matches the current no-spend plan and has not expired",
        "authorizes_paid_run": False,
    }
    changed_plan = {**plan, "possible_requests": 3}
    assert (
        verify_approval_receipt(receipt, changed_plan, now=now)["state"] == "mismatch"
    )
    assert (
        verify_approval_receipt(
            receipt, plan, now=datetime(2026, 9, 6, tzinfo=timezone.utc)
        )["state"]
        == "expired"
    )


def test_write_approval_receipt_keeps_an_existing_parent_directory_accessible(
    tmp_path,
):
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)
    receipt_path = shared / "receipt.json"

    write_approval_receipt(receipt_path, {"schema_version": 1}, replace=False)

    assert stat.S_IMODE(shared.stat().st_mode) == 0o755
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600


def _repository_with_signal(workspace):
    _git(workspace, "init")
    _git(workspace, "config", "user.email", "test@example.invalid")
    _git(workspace, "config", "user.name", "Test User")
    (workspace / "app.py").write_text('model = "gpt-5.4-mini"\n')
    (workspace / "locked.py").write_text("x = 1\n")
    _git(workspace, "add", ".")
    _git(workspace, "commit", "-m", "initial")
    (workspace / "app.py").write_text('model = "gpt-5.5"\n')
    (workspace / "locked.py").write_text('prompt = "changed"\n')


def _deny_reading(monkeypatch, name, method):
    """Make one path unreadable even when the tests run as root."""
    original = getattr(Path, method)

    def guarded(self, *args, **kwargs):
        if self.name == name:
            raise PermissionError(13, "Permission denied", str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, guarded)


def test_git_change_plan_reports_a_file_it_may_not_read(tmp_path, monkeypatch):
    _repository_with_signal(tmp_path)
    locked = tmp_path / "locked.py"
    locked.chmod(0)
    _deny_reading(monkeypatch, "locked.py", "read_text")
    try:
        plan = git_change_plan(tmp_path, "HEAD")
    finally:
        locked.chmod(0o644)

    assert plan["files_unreadable"] == 1
    assert plan["unreadable_files"] == ["locked.py"]
    assert plan["plan_incomplete"] is True
    assert plan["requires_preflight_review"] is True
    assert plan["notes"][0].startswith("Plan incomplete: 1 file could not be read")
    assert [(item["path"], item["kind"]) for item in plan["triggers"]] == [
        ("app.py", "model_id")
    ]


def _locked_directory_repository(workspace):
    _git(workspace, "init")
    _git(workspace, "config", "user.email", "test@example.invalid")
    _git(workspace, "config", "user.name", "Test User")
    (workspace / "sub").mkdir()
    (workspace / "sub" / "p.py").write_text("x = 1\n")
    _git(workspace, "add", ".")
    _git(workspace, "commit", "-m", "initial")


def _lock_directory(monkeypatch, directory, names=()):
    directory.chmod(0)
    if os.geteuid() == 0:  # root ignores the mode: simulate the denial
        for method in ("lstat", "stat", "read_text"):
            _deny_reading(monkeypatch, "p.py", method)
        _deny_reading(monkeypatch, "new.py", "stat")
        for name in names:
            for method in ("lstat", "stat", "read_text"):
                _deny_reading(monkeypatch, name, method)


def test_git_change_plan_reports_a_file_in_a_directory_it_may_not_enter(
    tmp_path, monkeypatch
):
    _locked_directory_repository(tmp_path)
    sub = tmp_path / "sub"
    (sub / "p.py").write_text('model = "gpt-5.5"\nprompt = "changed"\n')
    _lock_directory(monkeypatch, sub)
    try:
        plan = git_change_plan(tmp_path, "HEAD")
    finally:
        sub.chmod(0o755)

    assert "sub/p.py" in plan["unreadable_files"]
    assert "sub/p.py" not in plan["deleted_files"]
    assert plan["plan_incomplete"] is True
    assert plan["requires_preflight_review"] is True


def test_git_change_plan_lists_a_staged_new_file_in_a_directory_it_may_not_enter(
    tmp_path, monkeypatch
):
    _locked_directory_repository(tmp_path)
    sub = tmp_path / "sub"
    (sub / "new.py").write_text('prompt = "new"\n')
    _git(tmp_path, "add", "sub/new.py")
    _lock_directory(monkeypatch, sub)
    try:
        plan = git_change_plan(tmp_path, "HEAD")
    finally:
        sub.chmod(0o755)

    assert "sub/new.py" in plan["changed_files"]
    assert "sub/new.py" in plan["unreadable_files"]
    assert plan["plan_incomplete"] is True


def test_git_change_plan_counts_a_file_that_is_not_utf8_as_unreadable(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "Test User")
    (tmp_path / "keep.txt").write_text("x\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "initial")
    (tmp_path / "prompt.py").write_bytes('prompt = "hi"\n'.encode("utf-16"))

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["files_unreadable"] == 1
    assert plan["unreadable_files"] == ["prompt.py"]
    assert plan["plan_incomplete"] is True
    assert plan["requires_preflight_review"] is True
    assert plan["triggers"] == []


def test_git_change_plan_without_unreadable_files_is_not_marked_incomplete(tmp_path):
    _repository_with_signal(tmp_path)

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["files_unreadable"] == 0
    assert plan["unreadable_files"] == []
    assert plan["plan_incomplete"] is False
    assert len(plan["notes"]) == 2
    assert not plan["notes"][0].startswith("Plan incomplete")


def test_git_change_plan_does_not_count_a_dangling_symlink_as_unreadable(tmp_path):
    _repository_with_signal(tmp_path)
    (tmp_path / "dangling.py").symlink_to(tmp_path / "missing.py")

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["files_unreadable"] == 0
    assert plan["plan_incomplete"] is False


def test_git_change_plan_lists_an_unreadable_name_that_is_not_utf8(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "Test User")
    (tmp_path / "keep.txt").write_text("x\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "initial")
    odd = os.fsdecode(b"bad-\xff.py")
    (tmp_path / odd).write_bytes(b"\xff\xfe\x00")

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["unreadable_files"] == ["bad-\\xff.py"]
    json.dumps(plan).encode("utf-8")


def _commit_initial(workspace):
    _git(workspace, "init")
    _git(workspace, "config", "user.email", "test@example.invalid")
    _git(workspace, "config", "user.name", "Test User")
    (workspace / "keep.txt").write_text("x\n")
    _git(workspace, "add", ".")
    _git(workspace, "commit", "-m", "initial")


def test_git_change_plan_leaves_a_non_utf8_file_the_audit_skips_alone(tmp_path):
    _commit_initial(tmp_path)
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\xff\xfe\x00")

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["changed_files"] == ["logo.png"]
    assert plan["files_unreadable"] == 0
    assert plan["plan_incomplete"] is False
    assert plan["requires_preflight_review"] is False


def test_git_change_plan_reports_a_directory_git_could_not_open(tmp_path, monkeypatch):
    _commit_initial(tmp_path)
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "new.py").write_text('model = "gpt-5.5"\n')
    secret.chmod(0)
    if os.geteuid() == 0:  # root opens it anyway: add Git's warning
        real = change_plan_module.run_git

        def warned(repository, *arguments, **kwargs):
            done = real(repository, *arguments, **kwargs)
            if "--others" in arguments:
                done.stderr = "warning: could not open directory 'secret/': x\n"
            return done

        monkeypatch.setattr(change_plan_module, "run_git", warned)
    try:
        plan = git_change_plan(tmp_path, "HEAD")
    finally:
        secret.chmod(0o755)

    assert plan["unreadable_files"] == ["secret/"]
    assert plan["plan_incomplete"] is True
    assert plan["requires_preflight_review"] is True


def test_git_change_plan_counts_a_non_utf8_file_removed_from_the_index_once(tmp_path):
    _commit_initial(tmp_path)
    (tmp_path / "s.py").write_bytes("x = 1\n".encode("utf-16"))
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "utf16")
    _git(tmp_path, "rm", "--cached", "-q", "s.py")

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["unreadable_files"] == ["s.py"]
    assert plan["files_unreadable"] == 1
    assert plan["notes"][0].startswith("Plan incomplete: 1 file ")


def test_git_change_plan_counts_a_staged_then_edited_non_utf8_file_once(tmp_path):
    _commit_initial(tmp_path)
    (tmp_path / "s.py").write_bytes("x = 1\n".encode("utf-16"))
    _git(tmp_path, "add", "s.py")
    (tmp_path / "s.py").write_bytes("x = 2\n".encode("utf-16"))

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["unreadable_files"] == ["s.py"]
    assert plan["files_unreadable"] == 1


def _warn_unopened(monkeypatch, warning):
    """Add Git's warning to the untracked listing, as a locked directory would."""
    real = change_plan_module.run_git

    def warned(repository, *arguments, **kwargs):
        done = real(repository, *arguments, **kwargs)
        if "--others" in arguments:
            done.stderr = warning
        return done

    monkeypatch.setattr(change_plan_module, "run_git", warned)


def test_git_change_plan_lists_a_directory_git_warns_about_twice_once(
    tmp_path, monkeypatch
):
    _commit_initial(tmp_path)
    _warn_unopened(monkeypatch, "warning: could not open directory 'secret/': x\n" * 2)

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["unreadable_files"] == ["secret/"]
    assert plan["files_unreadable"] == 1


def test_git_change_plan_counts_an_unopened_directory_and_each_tracked_file_in_it(
    tmp_path, monkeypatch
):
    _locked_directory_repository(tmp_path)
    sub = tmp_path / "sub"
    (sub / "b.py").write_text("y = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "second")
    (sub / "p.py").write_text("x = 2\n")
    (sub / "b.py").write_text("y = 2\n")
    _lock_directory(monkeypatch, sub, ("b.py",))
    if os.geteuid() == 0:  # root lists the directory: add Git's warning
        _warn_unopened(monkeypatch, "warning: could not open directory 'sub/': x\n")
    try:
        plan = git_change_plan(tmp_path, "HEAD")
    finally:
        sub.chmod(0o755)

    assert plan["unreadable_files"] == ["sub/", "sub/b.py", "sub/p.py"]
    assert plan["files_unreadable"] == 3
    assert "3 files" in plan["notes"][0]


def test_git_change_plan_reports_a_symlink_loop_as_unreadable(tmp_path):
    _commit_initial(tmp_path)
    (tmp_path / "a.py").symlink_to("b.py")
    (tmp_path / "b.py").symlink_to("a.py")

    plan = git_change_plan(tmp_path, "HEAD")

    assert sorted(plan["unreadable_files"]) == ["a.py", "b.py"]
    assert plan["plan_incomplete"] is True


def test_git_change_plan_reports_a_symlink_outside_the_repository_as_unreadable(
    tmp_path,
):
    repo = tmp_path / "repo"
    repo.mkdir()
    _commit_initial(repo)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "prompt.py").write_text('MODEL = "gpt-4o"\n')
    (repo / "link.py").symlink_to("../outside/prompt.py")

    plan = git_change_plan(repo, "HEAD")

    assert plan["changed_files"] == ["link.py"]
    assert plan["unreadable_files"] == ["link.py"]
    assert plan["files_unreadable"] == 1
    assert plan["plan_incomplete"] is True
    assert plan["requires_preflight_review"] is True
    assert plan["triggers"] == []


def test_git_change_plan_reports_a_deleted_file_that_is_not_utf8(tmp_path):
    _commit_initial(tmp_path)
    (tmp_path / "prompt.py").write_bytes('prompt = "hi"\n'.encode("utf-16"))
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "prompt")
    (tmp_path / "prompt.py").unlink()

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["deleted_files"] == ["prompt.py"]
    assert plan["unreadable_files"] == ["prompt.py"]
    assert plan["plan_incomplete"] is True


def test_git_change_plan_reads_a_file_removed_from_the_index_but_on_disk(tmp_path):
    _commit_initial(tmp_path)
    (tmp_path / "same.py").write_text("x = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "same")
    _git(tmp_path, "rm", "--cached", "-q", "same.py")
    (tmp_path / "same.py").write_text('model = "gpt-5.5"\n')

    plan = git_change_plan(tmp_path, "HEAD")

    assert [item["model"] for item in plan["triggers"] if "change" not in item] == [
        "gpt-5.5"
    ]


def test_git_change_plan_reads_the_staged_copy_of_a_file(tmp_path):
    _commit_initial(tmp_path)
    (tmp_path / "f.py").write_text("x = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "f")
    (tmp_path / "f.py").write_text('prompt = "staged"\n')
    _git(tmp_path, "add", "f.py")
    (tmp_path / "f.py").write_text("x = 1\n")

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["triggers"] == [
        {
            "kind": "contract_surface",
            "path": "f.py",
            "line": 1,
            "field": "prompt",
            "change": "staged",
        }
    ]


def test_git_change_plan_reads_a_staged_file_named_like_a_stage_prefix(tmp_path):
    _commit_initial(tmp_path)
    (tmp_path / "foo.py").write_text("x = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "foo")
    (tmp_path / "0:foo.py").write_text('model = "gpt-5.5"\n')
    _git(tmp_path, "add", "0:foo.py")
    (tmp_path / "0:foo.py").unlink()

    plan = git_change_plan(tmp_path, "HEAD")

    assert [(item["path"], item["model"]) for item in plan["triggers"]] == [
        ("0:foo.py", "gpt-5.5")
    ]


def test_git_change_plan_scans_a_deleted_non_utf8_file_the_audit_skips(tmp_path):
    _commit_initial(tmp_path)
    (tmp_path / "notes.txt").write_bytes(
        'model = "gpt-5.5"  # caf\xe9\n'.encode("latin-1")
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "notes")
    (tmp_path / "notes.txt").unlink()

    plan = git_change_plan(tmp_path, "HEAD")

    assert [(item["model"], item["change"]) for item in plan["triggers"]] == [
        ("gpt-5.5", "deleted")
    ]
    assert plan["files_unreadable"] == 0
    assert plan["requires_preflight_review"] is True


_TOKEN_URL = "https://proxy.example:8443/tok-PIN123/v1"
_TOKEN_CONFIG = {
    "prompt": "ok",
    "models": [
        {"provider": "openai_compatible", "model": "router", "base_url": _TOKEN_URL}
    ],
}
# Computed with the unmodified approval code (a3110a8) for _RECORDED_PLAN.
_RECORDED_PLAN_SHA256 = (
    "f9c48f811e69067a92c4f108cb5b49d57457eb1617bf10a3865f31de7ff69418"
)
_RECORDED_PLAN = {
    "benchmark": "b",
    "models": [
        {"provider": "openai_compatible", "model": "router", "base_url": _TOKEN_URL}
    ],
    "tests": ["t"],
    "possible_requests": 5,
    "maximum_estimated_cost_usd": 0.01,
}
_NOW = datetime(2026, 11, 6, tzinfo=timezone.utc)


def _recorded_receipt():
    return {
        "schema_version": 1,
        "kind": "llm-preflight-approval-receipt",
        "created_at": _NOW.isoformat(),
        "expires_at": "2099-01-01T00:00:00+00:00",
        "note": "n",
        "plan_sha256": _RECORDED_PLAN_SHA256,
        "bounds": {"possible_requests": 5, "maximum_estimated_cost_usd": 0.01},
        "recorded_human_approval": True,
        "authorizes_paid_run": False,
    }


def test_recorded_receipt_still_verifies_with_a_token_in_base_url():
    receipt = _recorded_receipt()

    assert verify_approval_receipt(receipt, _RECORDED_PLAN, now=_NOW)["state"] == (
        "recorded"
    )
    assert (
        verify_approval_receipt(receipt, dry_run_output(_RECORDED_PLAN), now=_NOW)[
            "state"
        ]
        == "mismatch"
    )


def test_dry_run_plan_keeps_the_written_base_url():
    plan = dry_run_plan(_TOKEN_CONFIG, None, today=date(2026, 11, 6))

    assert plan["models"][0]["base_url"] == _TOKEN_URL


def test_dry_run_output_masks_without_changing_the_plan():
    plan = dry_run_plan(_TOKEN_CONFIG, None, today=date(2026, 11, 6))
    before = copy.deepcopy(plan)
    plan["models"].append({"model": "n"})
    before["models"].append({"model": "n"})

    output = dry_run_output(plan)

    assert plan == before
    assert output["models"][0]["base_url"] == "https://proxy.example:8443/[REDACTED]"
    assert "base_url" not in output["models"][1]
    assert set(output) == set(plan) | {"models_data"}


def test_cli_receipt_mismatches_when_only_the_url_path_token_changes(
    monkeypatch, tmp_path, capsys
):
    def write_config(token):
        config = tmp_path / "benchmark.json"
        config.write_text(
            json.dumps(
                {
                    "prompt": "ok",
                    "models": [
                        {
                            "provider": "openai_compatible",
                            "model": "router",
                            "base_url": f"https://proxy.example/{token}/v1",
                        }
                    ],
                }
            )
        )
        return str(config)

    def run(*args):
        monkeypatch.setattr(
            sys, "argv", ["llm-preflight", *args, "--dry-run", "--json"]
        )
        monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 11, 6))
        try:
            cli.main()
            code = 0
        except SystemExit as exit_info:
            code = exit_info.code
        return code, json.loads(capsys.readouterr().out)

    receipt = str(tmp_path / "approval.json")
    run(
        write_config("tok-one"),
        "--no-env-file",
        "--approval-receipt",
        receipt,
        "--approval-note",
        "Reviewed.",
        "--approval-expires-at",
        "2099-01-01T00:00:00+00:00",
    )
    same_code, same = run(
        write_config("tok-one"), "--no-env-file", "--verify-approval-receipt", receipt
    )
    code, changed = run(
        write_config("tok-two"), "--no-env-file", "--verify-approval-receipt", receipt
    )

    assert (same_code, same["approval_verification"]["state"]) == (0, "recorded")
    assert (code, changed["approval_verification"]["state"]) == (1, "mismatch")


def _schema_plan(kind):
    schema = {"type": "object", "properties": {"token_type": {"type": kind}}}
    return dry_run_plan(
        {
            "name": "checkout",
            "prompt": "Reply with ok.",
            "models": [{"provider": "mock", "model": "local", "response": "ok"}],
            "request": {"provider_options": {"response_schema": schema}},
            "repetitions": 1,
            "warmups": 0,
        }
    )


def test_approval_receipt_mismatches_when_a_credential_named_request_schema_field_changes():
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)
    receipt = create_approval_receipt(
        _schema_plan("string"),
        note="Reviewed the bounded checkout.",
        expires_at="2026-11-17T00:00:00+00:00",
        now=now,
    )

    def state(kind):
        return verify_approval_receipt(receipt, _schema_plan(kind), now=now)["state"]

    assert state("string") == "recorded"
    assert state("integer") == "mismatch"


def test_approval_receipt_mismatches_when_a_string_in_request_schema_data_changes():
    now = datetime(2026, 10, 17, tzinfo=timezone.utc)

    def plan(value):
        schema = {"type": "string", "enum": [{"token_type": value}]}
        return dry_run_plan(
            {
                "name": "checkout",
                "prompt": "Reply with ok.",
                "models": [{"provider": "mock", "model": "local", "response": "ok"}],
                "request": {"provider_options": {"response_schema": schema}},
                "repetitions": 1,
                "warmups": 0,
            }
        )

    receipt = create_approval_receipt(
        plan("bearer"),
        note="Reviewed the bounded checkout.",
        expires_at="2026-11-17T00:00:00+00:00",
        now=now,
    )

    def state(value):
        return verify_approval_receipt(receipt, plan(value), now=now)["state"]

    assert state("bearer") == "recorded"
    assert state("mac") == "mismatch"


@pytest.mark.parametrize(
    "field",
    [{"const": "marker-value"}, {"enum": [{"token_type": "marker-value"}]}],
    ids=["property", "enum"],
)
def test_dry_run_output_still_redacts_credential_named_schema_fields(
    monkeypatch, tmp_path, capsys, field
):
    schema = {"type": "object", "properties": {"token_type": field}}
    config = {
        "prompt": "Reply with ok.",
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
        "request": {"provider_options": {"response_schema": schema}},
    }
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config))
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(path), "--dry-run", "--json"]
    )
    cli.main()
    printed = capsys.readouterr().out
    served = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "dry_run_plan", "arguments": {"config": path.name}},
        },
        tmp_path,
    )["result"]
    assert served["isError"] is False
    for output in (printed, json.dumps(served)):
        assert "[REDACTED]" in output
        assert "marker-value" not in output


def _empty_repository(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "Test User")
    _git(tmp_path, "commit", "--allow-empty", "-m", "initial")


@pytest.mark.parametrize(
    "name,text,expected",
    [
        ("app.py", 'model = f"gpt-{tier}"\n', [("runtime_built", 1)]),
        ("app.py", '\nrun(model=os.environ["M"])\n', [("runtime_built", 2)]),
        ("config.yaml", "model: the large one\n", [("skipped", 1)]),
        (
            "app.py",
            'a = dict(model="gpt-5.5")\nb = dict(model=f"gpt-{tier}")\n',
            [("model_id", 1), ("runtime_built", 2)],
        ),
        (
            "app.py",
            'prompt = "hi"\nmodel = f"gpt-{tier}"\n',
            [("contract_surface", 1), ("runtime_built", 2)],
        ),
        (
            "app.py",
            'run(model=f"a-{x}", model_id=f"b-{y}")\n',
            [("runtime_built", 1)],
        ),
    ],
    ids=["f-string", "environment", "skipped", "beside-id", "beside-prompt", "line"],
)
def test_change_plan_asks_for_review_of_unverified_model_places(
    tmp_path, name, text, expected
):
    _empty_repository(tmp_path)
    (tmp_path / name).write_text(text, encoding="utf-8")

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["requires_preflight_review"] is True
    assert [(item["kind"], item["line"]) for item in plan["triggers"]] == expected


def test_change_plan_marks_a_deleted_runtime_built_model(tmp_path):
    _empty_repository(tmp_path)
    (tmp_path / "app.py").write_text('model = f"gpt-{tier}"\n', encoding="utf-8")
    _git(tmp_path, "add", "app.py")
    _git(tmp_path, "commit", "-m", "app")
    (tmp_path / "app.py").unlink()

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["triggers"] == [
        {"kind": "runtime_built", "path": "app.py", "line": 1, "change": "deleted"}
    ]


def test_git_change_plan_does_not_count_a_non_utf8_file_in_a_skipped_folder(
    tmp_path,
):
    _commit_initial(tmp_path)
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "lib.py").write_bytes(b"# caf\xe9\n")

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["changed_files"] == ["node_modules/lib.py"]
    assert plan["files_unreadable"] == 0
    assert plan["plan_incomplete"] is False


def test_git_change_plan_reads_every_deleted_path_and_its_mode(tmp_path):
    _commit_initial(tmp_path)
    (tmp_path / "a.py").write_text('model = "gpt-5.5"\n')
    (tmp_path / "b.py").write_text('model = "gpt-5.5"\n')
    head = _git(tmp_path, "rev-parse", "HEAD").stdout.strip()
    _git(tmp_path, "add", ".")
    _git(tmp_path, "update-index", "--add", "--cacheinfo", f"160000,{head},vendor")
    _git(tmp_path, "commit", "-m", "files and a submodule")
    (tmp_path / "a.py").unlink()
    (tmp_path / "b.py").unlink()
    _git(tmp_path, "rm", "--cached", "-q", "vendor")

    plan = git_change_plan(tmp_path, "HEAD")

    assert plan["deleted_files"] == ["a.py", "b.py", "vendor"]
    # A submodule has no text to read; it is the third deleted path.
    assert plan["unreadable_files"] == ["vendor"]


# Built from parts, so the secret scan stays clean.
_KEY_NAME = "sk-" + "abcdefghijklmnop123"


def _change_plan_cli(monkeypatch, capsys, workspace, config, *flags):
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--change-plan", "HEAD", *flags],
    )
    cli.main()
    return capsys.readouterr().out


def _project_with_config(workspace, folder):
    """A committed project whose config and sources sit under `folder`."""
    root = _repository(workspace)
    (root / folder).mkdir(parents=True)
    config = root / folder / "benchmark.json"
    config.write_text(
        '{"prompt":"Reply with ok","validation":{"exact":"ok"},'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )
    for name in ("app.py", "gone.py"):
        (root / folder / name).write_text('model = "gpt-5.4-mini"\n')
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "initial")
    (root / folder / "app.py").write_text('model = "gpt-5.5"\n')
    return root, config.relative_to(root)


@pytest.mark.parametrize("flags", [(), ("--json",)], ids=["text", "json"])
def test_change_plan_masks_a_credential_shaped_path(
    tmp_path, monkeypatch, capsys, flags
):
    root, config = _project_with_config(tmp_path / "p", _KEY_NAME)
    (root / _KEY_NAME / "gone.py").unlink()
    (root / _KEY_NAME / "blob.py").write_bytes(b"\xff\xfe\x00")

    out = _change_plan_cli(monkeypatch, capsys, root, config, *flags)

    assert _KEY_NAME not in out
    assert "[REDACTED]/blob.py" in out
    assert "[REDACTED]/benchmark.json' --dry-run" in out
    if flags:
        plan = json.loads(out)["change_plan"]
        assert plan["changed_files"] == [
            "[REDACTED]/app.py",
            "[REDACTED]/blob.py",
            "[REDACTED]/gone.py",
        ]
        assert plan["deleted_files"] == ["[REDACTED]/gone.py"]
        assert plan["unreadable_files"] == ["[REDACTED]/blob.py"]
        assert {trigger["path"] for trigger in plan["triggers"]} == {
            "[REDACTED]/app.py",
            "[REDACTED]/gone.py",
        }


def test_change_plan_counts_each_masked_unreadable_file(tmp_path):
    root, _ = _project_with_config(tmp_path / "p", "src")
    for name in (_KEY_NAME + ".py", "sk-" + "zyxwvutsrqponm987.py"):
        (root / name).write_bytes(b"\xff\xfe\x00")

    plan = git_change_plan(root, "HEAD")

    assert plan["files_unreadable"] == 2
    assert plan["unreadable_files"] == ["[REDACTED]", "[REDACTED]"]


def test_change_plan_shows_a_locale_path_as_before(tmp_path):
    root, _ = _project_with_config(tmp_path / "p", "locales/sk-SK")

    plan = git_change_plan(root, "HEAD")

    assert plan["changed_files"] == ["locales/sk-SK/app.py"]
    assert plan["triggers"][0]["path"] == "locales/sk-SK/app.py"
