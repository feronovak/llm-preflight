"""The `mode: retirement-pr` steps of action.yml and its workflow template.

The step scripts run with bash against a local bare remote, a `gh` shim that
keeps one pull request in a directory, and the package from source with a
test-only `sitecustomize` that fixes the retirement rows and answers the paid
smoke without a provider. Nothing here touches the network.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "retirement_repo"
BRANCH = "llm-preflight/retirement-fix"
REPOSITORY = "acme/app"
# A hang guard, not a speed check: a loaded machine runs a step many times slower.
HANG_GUARD_SECONDS = 600
EXIT_FAIL = 1
EXIT_INCONCLUSIVE = 3
APPROVE_STEP = "Run the approved retirement check"
PREPARE_STEP = "Open or update the retirement fix pull request"

SITECUSTOMIZE = """
import os
import signal
from datetime import date

from llm_preflight import clock
from llm_preflight import env, retirements, runner

row = {"as_of": "2026-11-19", "source_url": "https://example.test/deprecations"}
retirements.PUBLIC_RETIREMENTS = {
    ("openai", "gpt-4o"): {
        **row,
        "status": "deprecated",
        "replacement": "gpt-5.6-luna",
        "retirement_date": "2027-01-14",
    },
    ("openai", "gpt-5.6-luna"): {**row, "status": "active"},
}
clock.today_utc = lambda: date(2026, 11, 20)


def benchmark(config, **kwargs):
    with open(os.environ["CALLS_FILE"], "a") as handle:
        handle.write("request\\n")
    state = os.environ.get("SMOKE_STATE", "pass")
    if state == "broken":
        # The CLI exits 2 for this too, after its requests.
        raise ValueError("a provider request may already have been sent")
    if state == "interrupted":
        raise KeyboardInterrupt
    if state == "killed":
        # The runner kills a cancelled step's shell while the request runs.
        os.kill(os.getppid(), signal.SIGKILL)
        os._exit(137)
    return {
        "decision": {"state": state, "reason": "canned " + state},
        "models": [{"samples": [{"ok": True, "attempts": 1}, {"ok": True}]}],
    }


runner.run_benchmark = benchmark
env.load_env_file = lambda path: set()
runner.redact_result = lambda result: result
runner.save_result = lambda result, out: out / "saved.json"
"""

GH_SHIM = """#!{python}
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

state = Path(os.environ["GH_STATE"])
args = sys.argv[1:]
with open(state / "log", "a") as log:
    log.write(" ".join(args) + "\\n")


def option(name):
    return args[args.index(name) + 1] if name in args else None


def put(name, value):
    (state / name).write_text(value)


def get(name, default=""):
    path = state / name
    return path.read_text() if path.exists() else default


def git(*cmd):
    return subprocess.run(["git", "--git-dir", os.environ["GH_REMOTE"], *cmd],
                          capture_output=True, text=True, check=True).stdout.strip()


def answer(fields, available, jq):
    # What gh prints: only the requested --json fields, through --jq if given.
    if not fields:
        sys.exit("gh: --json needs fields")
    unknown = [f for f in fields.split(",") if f not in available]
    if unknown:
        sys.exit("gh: unknown JSON field: " + ",".join(unknown))
    data = {f: available[f] for f in fields.split(",")}
    if not jq:
        print(json.dumps(data))
        return
    done = subprocess.run(["jq", "-r", jq], input=json.dumps(data),
                          capture_output=True, text=True)
    if done.returncode:
        sys.exit("gh: bad --jq: " + done.stderr)
    sys.stdout.write(done.stdout)


command = args[:2]
if command == ["repo", "view"]:
    answer(option("--json"), {"defaultBranchRef": {"name": "main"}}, option("--jq"))
elif command == ["pr", "list"]:
    # A fork's pull request with the same branch name matches --head too, and
    # the newest comes first.
    pulls = [{"number": int(n), "isCrossRepository": True}
             for n in get("fork_prs").split()]
    if (state / "number").exists():
        pulls.append({"number": 1, "isCrossRepository": False})
    fields = option("--json").split(",")
    if set(fields) - {"number", "isCrossRepository"}:
        sys.exit("gh: unknown JSON field: " + option("--json"))
    listed = [{f: pull[f] for f in fields} for pull in pulls]
    done = subprocess.run(["jq", "-r", option("--jq")], input=json.dumps(listed),
                          capture_output=True, text=True, check=True)
    sys.stdout.write(done.stdout)
elif command == ["pr", "create"]:
    put("number", "1")
    put("draft", "true")
    put("title", option("--title"))
    shutil.copy(option("--body-file"), state / "body")
elif command == ["pr", "edit"]:
    if get("edit_error"):
        sys.exit("gh: HTTP 502")
    if option("--title"):
        put("title", option("--title"))
    shutil.copy(option("--body-file"), state / "body")
    put("edited", "true")
elif command == ["pr", "ready"]:
    if get("undo_error") and "--undo" in args:
        sys.exit("gh: HTTP 502")
    put("draft", "true" if "--undo" in args else "false")
elif command == ["pr", "view"]:
    if get("head_error") and option("--json") == "headRefOid":
        sys.exit("gh: HTTP 502")
    if get("view_error") and (state / "edited").exists():
        sys.exit("gh: HTTP 502")
    count = get("commits") or git("rev-list", "--count", "main..{branch}")
    answer(option("--json"), {
        "isDraft": get("draft", "true") == "true",
        "headRefName": get("head", "{branch}"),
        "isCrossRepository": get("cross", "false") == "true",
        "state": get("pr_state", "OPEN"),
        "headRefOid": get("moved_head") if (state / "edited").exists()
        and get("moved_head") else git("rev-parse", "{branch}"),
        "commits": [{"oid": str(n)} for n in range(int(count))],
    }, option("--jq"))
elif command[0] == "api" and args[1].endswith("/permission"):
    if get("permission_error"):
        sys.exit("gh: Resource not accessible by integration (HTTP 403)")
    answer("permission", {"permission": get("permission", "write")}, option("--jq"))
elif command[0] == "api":
    sha = args[1].rsplit("/", 1)[1]
    parents = git("rev-list", "--parents", "-n1", sha).split()[1:]
    answer("parents", {"parents": [{"sha": p} for p in parents]}, option("--jq"))
else:
    sys.exit("unexpected gh call: " + " ".join(args))
"""


def _action():
    return (ROOT / "action.yml").read_text()


def _step(name):
    return _action().split(f"- name: {name}\n", 1)[1].split("\n    - ", 1)[0] + "\n"


def _script(name):
    return textwrap.dedent(_step(name).split("run: |\n", 1)[1])


def _python_env(name):
    """The Python variables a step declares; they override the job's."""
    return dict(re.findall(r'^        (PYTHON\w+): "(.*)"$', _step(name), re.MULTILINE))


class Sandbox:
    """A bare remote, a checkout of the default branch, shims and a clock."""

    def __init__(self, tmp_path):
        self.root = tmp_path
        self.remote = tmp_path / "origin.git"
        self.gh_state = tmp_path / "gh"
        self.gh_state.mkdir()
        self.calls = tmp_path / "provider-calls"
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        mock = tmp_path / "mock"
        mock.mkdir()
        (mock / "sitecustomize.py").write_text(SITECUSTOMIZE)
        gh = self.bin / "gh"
        gh.write_text(
            GH_SHIM.replace("{python}", sys.executable).replace("{branch}", BRANCH)
        )
        gh.chmod(0o755)
        command = self.bin / "llm-preflight"
        command.write_text(
            f'#!/bin/bash\nPYTHONPATH="{mock}:{ROOT}" exec "{sys.executable}" '
            '-m llm_preflight "$@"\n'
        )
        command.chmod(0o755)
        (self.bin / "python").symlink_to(sys.executable)
        self.git("init", "--bare", "-b", "main", str(self.remote), cwd=tmp_path)
        seed = tmp_path / "seed"
        shutil.copytree(FIXTURE, seed)
        self.git("init", "-b", "main", cwd=seed)
        self.git("add", "-A", cwd=seed)
        self.git("commit", "-m", "seed", cwd=seed)
        self.git("push", str(self.remote), "main", cwd=seed)
        self.runs = 0

    def git(self, *args, cwd):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
        )

    def checkout(self):
        """A fresh clone of the default branch, as `actions/checkout` makes."""
        self.runs += 1
        target = self.root / f"checkout-{self.runs}"
        self.git(
            "clone", "--branch", "main", str(self.remote), str(target), cwd=self.root
        )
        return target

    def env(self, **variables):
        # Only what the steps need: no HOME, no provider keys of this machine.
        return {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "GH_STATE": str(self.gh_state),
            "GH_REMOTE": str(self.remote),
            "CALLS_FILE": str(self.calls),
            "GITHUB_STEP_SUMMARY": str(self.root / "summary.md"),
            "RUNNER_TEMP": str(self.root),
            "CONFIG": "benchmark.json",
            "SOURCE": ".",
            "GH_TOKEN": "test-token",
            "REPOSITORY": REPOSITORY,
            # A job env that puts the checkout on the import path.
            "PYTHONPATH": ".",
            **variables,
        }

    def prepare(self, checkout):
        return subprocess.run(
            ["bash", "-e", "-c", _script(PREPARE_STEP)],
            cwd=checkout,
            env=self.env(**_python_env(PREPARE_STEP)),
            capture_output=True,
            text=True,
            timeout=HANG_GUARD_SECONDS,
            check=False,
        )

    def approve(
        self,
        checkout,
        comment,
        *,
        association="MEMBER",
        action="created",
        pull_request=True,
        smoke="pass",
        env_file="",
        attempt="1",
        login="maintainer",
    ):
        event = {
            "action": action,
            "comment": {
                "body": comment,
                "author_association": association,
                "user": {"login": login},
                "html_url": "https://github.com/acme/app/pull/1#issuecomment-1",
            },
            "issue": {"number": 1},
        }
        if pull_request:
            event["issue"]["pull_request"] = {"url": "https://api.example.test/p/1"}
        path = self.root / "event.json"
        path.write_text(json.dumps(event))
        return subprocess.run(
            ["bash", "-e", "-c", _script(APPROVE_STEP)],
            cwd=checkout,
            env=self.env(
                EVENT_PATH=str(path),
                SMOKE_STATE=smoke,
                ENV_FILE=env_file,
                GITHUB_RUN_ATTEMPT=attempt,
                **_python_env(APPROVE_STEP),
            ),
            capture_output=True,
            text=True,
            timeout=HANG_GUARD_SECONDS,
            check=False,
        )

    def push_to_main(self, name, text):
        """A later commit on the default branch, as a merged change would be."""
        target = self.checkout()
        (target / name).write_text(text)
        self.git("add", "-A", cwd=target)
        self.git("commit", "-m", f"add {name}", cwd=target)
        self.git("push", "origin", "main", cwd=target)

    def pr(self, name):
        path = self.gh_state / name
        return path.read_text() if path.exists() else None

    def gh_log(self):
        return (self.gh_state / "log").read_text().splitlines()

    def provider_requests(self):
        return len(self.calls.read_text().splitlines()) if self.calls.exists() else 0

    def approval_line(self):
        match = re.search(r"`(/llm-preflight approve [^`]+)`", self.pr("body"))
        assert match, self.pr("body")
        return match.group(1)

    def remote_file(self, ref, path):
        shown = subprocess.run(
            ["git", "--git-dir", str(self.remote), "show", f"{ref}:{path}"],
            capture_output=True,
            text=True,
            check=True,
        )
        return shown.stdout


@pytest.fixture
def sandbox(tmp_path):
    return Sandbox(tmp_path)


@pytest.fixture
def prepared(sandbox):
    """Stage one done: the bot branch is pushed and the draft pull request open."""
    result = sandbox.prepare(sandbox.checkout())
    assert result.returncode == 0, result.stderr
    return sandbox


def test_action_opens_pr_when_a_retiring_id_is_inside_a_submodule(sandbox):
    inner = sandbox.root / "inner"
    inner.mkdir()
    sandbox.git("init", "-b", "main", cwd=inner)
    (inner / "lib.py").write_text('MODEL = "gpt-4o"\n')
    sandbox.git("add", "-A", cwd=inner)
    sandbox.git("commit", "-m", "inner", cwd=inner)
    seed = sandbox.checkout()
    sandbox.git(
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(inner),
        "sub",
        cwd=seed,
    )
    sandbox.git("commit", "-m", "add submodule", cwd=seed)
    sandbox.git("push", "origin", "main", cwd=seed)
    checkout = sandbox.checkout()
    sandbox.git(
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "--init",
        cwd=checkout,
    )

    result = sandbox.prepare(checkout)

    assert result.returncode == 0, result.stderr
    assert "gpt-5.6-luna" in sandbox.remote_file(BRANCH, "app.py")
    changed = subprocess.run(
        [
            "git",
            "--git-dir",
            str(sandbox.remote),
            "diff",
            "--name-only",
            f"main..{BRANCH}",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert "sub" not in changed and not any(c.startswith("sub/") for c in changed)
    assert "submodule" in sandbox.pr("body")


def test_action_opens_draft_pr_then_marks_ready_after_approved_pass(sandbox):
    result = sandbox.prepare(sandbox.checkout())

    assert result.returncode == 0, result.stderr
    assert sandbox.provider_requests() == 0
    assert "gpt-5.6-luna" not in sandbox.remote_file("main", "app.py")
    assert "gpt-5.6-luna" in sandbox.remote_file(BRANCH, "app.py")
    assert "gpt-5.6-luna" in sandbox.remote_file(BRANCH, "benchmark.json")
    workflow = ".github/workflows/ci.yml"
    assert sandbox.remote_file(BRANCH, workflow) == sandbox.remote_file(
        "main", workflow
    )
    tree = subprocess.run(
        [
            "git",
            "--git-dir",
            str(sandbox.remote),
            "ls-tree",
            "-r",
            "--name-only",
            BRANCH,
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert "retirement-candidate.json" not in tree
    assert sandbox.pr("draft") == "true"
    assert sandbox.pr("title") == "Replace retiring model IDs"
    assert "**Verdict: inconclusive** (paid check not approved)" in sandbox.pr("body")

    approved = sandbox.approve(sandbox.checkout(), sandbox.approval_line())

    assert approved.returncode == 0, approved.stderr
    assert sandbox.provider_requests() == 1
    assert sandbox.pr("draft") == "false"
    assert "**Verdict: pass**" in sandbox.pr("body")
    assert not any(
        line.startswith(("pr merge", "pr close")) for line in sandbox.gh_log()
    )


@pytest.mark.skipif(
    sys.version_info < (3, 11),
    reason="PREFL-817: PYTHONSAFEPATH needs Python 3.11; the Action runs 3.13",
)
def test_retirement_steps_never_run_python_from_the_checkout(sandbox):
    marker = sandbox.root / "planted-ran"
    planted = f"open({str(marker)!r}, 'a').write(__name__)\nraise SystemExit(97)\n"

    def checkout():
        target = sandbox.checkout()
        (target / "llm_preflight").mkdir()
        for name in ("json.py", "llm_preflight/__init__.py"):
            (target / name).write_text(planted)
        return target

    prepared = sandbox.prepare(checkout())
    assert not marker.exists(), prepared.stderr
    assert prepared.returncode == 0, prepared.stderr
    approved = sandbox.approve(checkout(), sandbox.approval_line())

    assert not marker.exists(), approved.stderr
    assert approved.returncode == 0, approved.stderr


@pytest.mark.parametrize(
    ("state", "exit_code"), [("fail", EXIT_FAIL), ("inconclusive", EXIT_INCONCLUSIVE)]
)
def test_not_passing_check_updates_the_body_and_keeps_the_draft(
    prepared, state, exit_code
):
    result = prepared.approve(
        prepared.checkout(), prepared.approval_line(), smoke=state
    )

    assert result.returncode == exit_code, result.stderr
    assert prepared.pr("draft") == "true"
    assert f"**Verdict: {state}**" in prepared.pr("body")


@pytest.mark.parametrize("permission", ["read", "none", ""])
def test_approval_needs_write_permission_on_the_repository(prepared, permission):
    (prepared.gh_state / "permission").write_text(permission)

    result = prepared.approve(prepared.checkout(), prepared.approval_line())

    assert result.returncode == 0, result.stderr
    assert "does not have write access" in result.stdout
    assert prepared.provider_requests() == 0
    assert prepared.pr("draft") == "true"


def test_approval_spends_nothing_when_the_permission_cannot_be_read(prepared):
    (prepared.gh_state / "permission_error").write_text("yes")

    result = prepared.approve(prepared.checkout(), prepared.approval_line())

    assert result.returncode != 0
    assert prepared.provider_requests() == 0
    assert prepared.pr("draft") == "true"


def test_login_with_an_underscore_may_approve(prepared):
    result = prepared.approve(
        prepared.checkout(), prepared.approval_line(), login="mona-cat_octo"
    )

    assert result.returncode == 0, result.stderr
    assert prepared.provider_requests() == 1
    assert prepared.pr("draft") == "false"
    assert any(
        "/collaborators/mona-cat_octo/permission" in c for c in prepared.gh_log()
    )


def test_admin_may_approve(prepared):
    (prepared.gh_state / "permission").write_text("admin")

    result = prepared.approve(prepared.checkout(), prepared.approval_line())

    assert result.returncode == 0, result.stderr
    assert prepared.pr("draft") == "false"


def test_head_that_moves_during_the_check_keeps_the_draft(prepared):
    (prepared.gh_state / "moved_head").write_text("0" * 40)

    result = prepared.approve(prepared.checkout(), prepared.approval_line())

    assert result.returncode == EXIT_FAIL, result.stderr
    assert "moved" in result.stdout
    assert prepared.provider_requests() == 1
    assert prepared.pr("draft") == "true"


def test_head_that_moves_turns_a_ready_pull_request_back_into_a_draft(prepared):
    line = prepared.approval_line()
    first = prepared.approve(prepared.checkout(), line)
    assert first.returncode == 0, first.stderr
    assert prepared.pr("draft") == "false"
    # The stub moves the head at the body edit of the run that follows.
    (prepared.gh_state / "edited").unlink()
    (prepared.gh_state / "moved_head").write_text("0" * 40)

    second = prepared.approve(prepared.checkout(), line)

    assert second.returncode == EXIT_FAIL, second.stderr
    assert "moved" in second.stdout
    assert prepared.pr("draft") == "true"


@pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_action_gate_accepts_owner_member_collaborator(prepared, association):
    result = prepared.approve(
        prepared.checkout(), prepared.approval_line(), association=association
    )

    assert result.returncode == 0, result.stderr
    assert prepared.provider_requests() == 1


@pytest.mark.parametrize(
    "case",
    [
        {"association": "NONE"},
        {"association": "CONTRIBUTOR"},
        {"association": "FIRST_TIME_CONTRIBUTOR"},
        {"association": ""},
        {"head": "feature/other"},
        {"cross": "true"},
        {"commits": "2"},
        {"pr_state": "CLOSED"},
        {"action": "edited"},
        {"pull_request": False},
    ],
    ids=lambda case: next(iter(case)) + "=" + str(next(iter(case.values()))),
)
def test_action_gate_requires_member_association_and_bot_branch(prepared, case):
    """A valid approval line from the wrong commenter or on the wrong pull request."""
    line = prepared.approval_line()
    for name in ("head", "cross", "pr_state", "commits"):
        if name in case:
            (prepared.gh_state / name).write_text(case[name])
    options = {
        k: v
        for k, v in case.items()
        if k not in ("head", "cross", "pr_state", "commits")
    }

    result = prepared.approve(prepared.checkout(), line, **options)

    assert result.returncode == 0, result.stderr
    assert prepared.provider_requests() == 0
    assert prepared.pr("draft") == "true"
    assert "Retirement check not run" in (prepared.root / "summary.md").read_text()


def test_comment_that_is_not_an_approval_is_ignored(prepared):
    result = prepared.approve(prepared.checkout(), "looks good, thanks")

    assert result.returncode == 0, result.stderr
    assert prepared.provider_requests() == 0


def test_malformed_approval_from_a_member_runs_nothing(prepared):
    comment = prepared.approval_line() + "\nplease go ahead"

    result = prepared.approve(prepared.checkout(), comment)

    assert result.returncode == 2
    assert prepared.provider_requests() == 0
    assert prepared.pr("draft") == "true"


def test_open_pr_is_updated_not_duplicated(prepared):
    (prepared.gh_state / "draft").write_text("false")  # it was marked ready before
    prepared.push_to_main("late.py", 'MODEL = "gpt-4o"\n')

    result = prepared.prepare(prepared.checkout())

    assert result.returncode == 0, result.stderr
    log = prepared.gh_log()
    assert sum(line.startswith("pr create") for line in log) == 1
    assert sum(line.startswith("pr edit 1") for line in log) == 1
    assert any(line.startswith("pr ready 1") and "--undo" in line for line in log)
    assert prepared.pr("draft") == "true"
    assert "gpt-5.6-luna" in prepared.remote_file(BRANCH, "late.py")
    commits = subprocess.run(
        [
            "git",
            "--git-dir",
            str(prepared.remote),
            "rev-list",
            "--count",
            f"main..{BRANCH}",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert commits == "1"


def test_unchanged_prepare_keeps_the_passed_verdict_and_ready_state(prepared):
    approved = prepared.approve(prepared.checkout(), prepared.approval_line())
    assert approved.returncode == 0, approved.stderr
    body = prepared.pr("body")
    branch = prepared.remote_file(BRANCH, "app.py")
    before = len(prepared.gh_log())
    sha = subprocess.run(
        ["git", "--git-dir", str(prepared.remote), "rev-parse", BRANCH],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    result = prepared.prepare(prepared.checkout())

    assert result.returncode == 0, result.stderr
    assert prepared.pr("draft") == "false"
    assert prepared.pr("body") == body
    assert "**Verdict: pass**" in body
    assert prepared.remote_file(BRANCH, "app.py") == branch
    assert [
        line
        for line in prepared.gh_log()[before:]
        if line.startswith(("pr edit", "pr ready", "pr create"))
    ] == []
    assert (
        subprocess.run(
            ["git", "--git-dir", str(prepared.remote), "rev-parse", BRANCH],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        == sha
    )


def test_unchanged_branch_without_an_open_pr_opens_one(prepared):
    (prepared.gh_state / "number").unlink()

    result = prepared.prepare(prepared.checkout())

    assert result.returncode == 0, result.stderr
    assert sum(line.startswith("pr create") for line in prepared.gh_log()) == 2
    assert prepared.pr("number") == "1"


def test_approval_is_skipped_when_the_pr_was_built_from_an_older_main(prepared):
    prepared.push_to_main("late.py", 'MODEL = "gpt-4o"\n')

    result = prepared.approve(prepared.checkout(), prepared.approval_line())

    assert result.returncode == 0, result.stderr
    assert prepared.provider_requests() == 0
    assert prepared.pr("draft") == "true"
    summary = (prepared.root / "summary.md").read_text()
    assert "built from an older default-branch commit; run prepare again" in summary


def test_approval_is_skipped_when_the_pr_has_more_than_one_commit(prepared):
    work = prepared.root / "bot"
    prepared.git(
        "clone", "--branch", BRANCH, str(prepared.remote), str(work), cwd=prepared.root
    )
    (work / "extra.txt").write_text("hand edit\n")
    prepared.git("add", "-A", cwd=work)
    prepared.git("commit", "-m", "hand edit", cwd=work)
    prepared.git("push", "origin", BRANCH, cwd=work)

    result = prepared.approve(prepared.checkout(), prepared.approval_line())

    assert result.returncode == 0, result.stderr
    assert prepared.provider_requests() == 0
    assert prepared.pr("draft") == "true"


def test_rerun_of_the_approval_job_does_not_spend_again(prepared):
    line = prepared.approval_line()
    first = prepared.approve(prepared.checkout(), line)
    assert first.returncode == 0, first.stderr
    assert prepared.provider_requests() == 1
    (prepared.gh_state / "draft").write_text("true")

    rerun = prepared.approve(prepared.checkout(), line, attempt="2")

    assert rerun.returncode == 0, rerun.stderr
    assert prepared.provider_requests() == 1
    assert prepared.pr("draft") == "true"
    assert "a re-run does not spend again" in (prepared.root / "summary.md").read_text()


def test_nothing_retiring_opens_no_pr(sandbox):
    checkout = sandbox.checkout()
    for path in ("app.py", "benchmark.json", ".github/workflows/ci.yml"):
        file = checkout / path
        file.write_text(file.read_text().replace("gpt-4o", "gpt-5.6-luna"))

    result = sandbox.prepare(checkout)

    assert result.returncode == 0, result.stderr
    assert not any(line.startswith("pr ") for line in sandbox.gh_log())
    assert "no pull request opened" in (sandbox.root / "summary.md").read_text()


def _remote_has_branch(sandbox):
    listed = subprocess.run(
        ["git", "--git-dir", str(sandbox.remote), "branch", "--list", BRANCH],
        capture_output=True,
        text=True,
        check=True,
    )
    return bool(listed.stdout.strip())


def test_row_with_overrides_alone_reports_the_reason_and_opens_no_pr(sandbox):
    checkout = sandbox.checkout()
    (checkout / "app.py").unlink()
    config = checkout / "benchmark.json"
    config.write_text(
        config.read_text().replace(
            '"gpt-4o"}', '"gpt-4o", "input_cost_per_million": 1}'
        )
    )

    result = sandbox.prepare(checkout)

    assert result.returncode == 0, result.stderr
    summary = (sandbox.root / "summary.md").read_text()
    assert "Nothing replaced: inconclusive" in summary
    assert "::warning::Nothing replaced" in result.stdout
    assert not any(line.startswith("pr ") for line in sandbox.gh_log())
    assert not _remote_has_branch(sandbox)


def test_prepare_from_another_branch_is_refused_before_any_edit(sandbox):
    checkout = sandbox.checkout()
    sandbox.git("checkout", "-b", "feature", cwd=checkout)
    (checkout / "unrelated.txt").write_text("untested\n")
    sandbox.git("add", "-A", cwd=checkout)
    sandbox.git("commit", "-m", "unrelated", cwd=checkout)

    result = sandbox.prepare(checkout)

    assert result.returncode == 1
    assert "not the tip of the default branch main" in result.stderr
    assert "gpt-4o" in (checkout / "app.py").read_text()
    assert not _remote_has_branch(sandbox)
    assert not any(line.startswith("pr create") for line in sandbox.gh_log())


def test_retirement_mode_rejects_run_paid_attest_sign(tmp_path):
    script = _script("Check the mode and its inputs")

    def check(mode, **inputs):
        variables = {
            "MODE": mode,
            "RUN_PAID": "false",
            "ATTEST": "false",
            "SIGN": "false",
        }
        return subprocess.run(
            ["bash", "-c", script],
            env={**os.environ, **variables, **inputs},
            capture_output=True,
            text=True,
            timeout=HANG_GUARD_SECONDS,
            check=False,
        )

    assert check("retirement-pr").returncode == 0
    for name in ("RUN_PAID", "ATTEST", "SIGN"):
        refused = check("retirement-pr", **{name: "true"})
        assert refused.returncode == 1
        assert "cannot be combined with run-paid, attest or sign" in refused.stderr
    assert check("other").returncode == 1
    assert (
        check("preflight", RUN_PAID="true", ATTEST="true", SIGN="true").returncode == 0
    )


@pytest.mark.parametrize(
    ("shim", "accepted"),
    [
        ("exit 2", False),
        # 2.26.0 has no such subcommand: it prints the main help and exits 0.
        ('echo "usage: llm-preflight [-h] [--doctor] config"', False),
        ('echo "usage: llm-preflight retirement-pr [--approve-comment FILE]"', True),
    ],
    ids=["fails", "old-cli-prints-main-help", "new-cli"],
)
def test_retirement_mode_needs_a_package_that_has_the_subcommand(
    tmp_path, shim, accepted
):
    script = _script("Check that the package has retirement-pr")
    command = tmp_path / "llm-preflight"
    command.write_text(f"#!/bin/bash\n{shim}\n")
    command.chmod(0o755)

    result = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=HANG_GUARD_SECONDS,
        check=False,
    )

    assert (result.returncode == 0) is accepted, result.stderr
    if not accepted:
        assert "package-version 2.27.0 or later" in result.stderr


def test_default_mode_unchanged():
    action = _action()
    inputs = action.split("inputs:\n", 1)[1].split("\nruns:", 1)[0]

    def default(name):
        block = re.search(rf"^  {name}:\n((?:    .*\n)+)", inputs, re.MULTILINE)
        assert block is not None, name
        return re.search(r"default: (.*)", block.group(1)).group(1)

    assert default("mode") == "preflight"
    assert default("config") == "benchmark.json"
    assert default("run-paid") == '"false"'
    assert default("env-file") == '""'
    assert default("attest") == '"false"'
    assert default("sign") == '"false"'
    assert default("source") == "."
    assert default("token") == "${{ github.token }}"
    assert "if: ${{ inputs.mode != 'retirement-pr' }}" in _step(
        "Run no-spend preflight checks"
    )
    assert (
        "if: ${{ inputs.mode != 'retirement-pr' && inputs.run-paid == 'true' }}"
        in _step("Run explicitly authorized paid smoke")
    )
    for name in (PREPARE_STEP, APPROVE_STEP):
        assert "inputs.mode == 'retirement-pr'" in _step(name)
    for name in ("Check the mode and its inputs", PREPARE_STEP, APPROVE_STEP):
        assert "${{" not in _script(name), name


TEMPLATE = (ROOT / "examples/github-actions/retirement-fix-pr.yml").read_text()


def _job(name):
    jobs = TEMPLATE.split("\njobs:\n", 1)[1]
    return re.split(r"\n  (?=[a-z-]+:\n)", "\n" + jobs)[1:][
        ["prepare", "approved-check"].index(name)
    ]


def test_template_serialises_per_job_not_per_workflow():
    assert not re.search(r"^concurrency:", TEMPLATE, re.MULTILINE)
    for name in ("prepare", "approved-check"):
        job = _job(name)
        assert "concurrency:" in job
        assert "cancel-in-progress: false" in job


def test_template_prepare_job_has_write_permissions_and_no_secrets():
    prepare = _job("prepare")
    assert "ref: ${{ github.event.repository.default_branch }}" in prepare

    assert prepare.startswith("prepare:")
    assert "contents: write" in prepare
    assert "pull-requests: write" in prepare
    assert "secrets." not in prepare
    assert "mode: retirement-pr" in prepare
    assert "github.event_name != 'issue_comment'" in prepare


def test_template_approved_check_is_gated_and_tests_the_default_branch():
    check = _job("approved-check")

    assert "github.event_name == 'issue_comment'" in check
    assert "github.event.issue.pull_request" in check
    assert '\'["OWNER", "MEMBER", "COLLABORATOR"]\'' in check
    assert "github.event.comment.author_association" in check
    assert "startsWith(github.event.comment.body, '/llm-preflight approve')" in check
    assert "ref: ${{ github.event.repository.default_branch }}" in check
    assert "persist-credentials: false" in check
    assert "contents: write" not in check
    assert "OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}" in check
    for head in ("pull_request.head", "head.sha", "head.ref", "refs/pull"):
        assert head not in TEMPLATE
    assert "pull_request_target" not in TEMPLATE
    assert TEMPLATE.count("secrets.") == 1
    assert re.search(r"^on:\n  schedule:", TEMPLATE, re.MULTILINE)
    assert "workflow_dispatch:" in TEMPLATE
    assert "types: [created]" in TEMPLATE


def test_prepare_with_a_changed_tracked_file_still_opens_the_pr(sandbox):
    checkout = sandbox.checkout()
    app = checkout / "app.py"
    app.write_text(app.read_text() + "# written by an earlier step\n")

    result = sandbox.prepare(checkout)

    assert result.returncode == 0, result.stderr
    assert "gpt-5.6-luna" in sandbox.remote_file(BRANCH, "app.py")


def test_prepare_omits_allow_dirty_for_an_older_package(sandbox):
    command = sandbox.bin / "llm-preflight"
    newer = sandbox.bin / "newer"
    command.rename(newer)
    command.write_text(
        "#!/bin/bash\n"
        'if [ "$*" = "retirement-pr --help" ]; then echo "--approve-comment"; exit 0; fi\n'
        'for arg in "$@"; do [ "$arg" != "--allow-dirty" ] || exit 64; done\n'
        f'exec "{newer}" "$@"\n'
    )
    command.chmod(0o755)

    result = sandbox.prepare(sandbox.checkout())

    assert result.returncode == 0, result.stderr
    assert "gpt-5.6-luna" in sandbox.remote_file(BRANCH, "app.py")


@pytest.mark.parametrize("own", [False, True], ids=["none-open", "one-open"])
def test_fork_pull_request_with_the_branch_name_is_never_taken(sandbox, own):
    if own:
        assert sandbox.prepare(sandbox.checkout()).returncode == 0
        sandbox.push_to_main("late.py", 'MODEL = "gpt-4o"\n')
    (sandbox.gh_state / "fork_prs").write_text("7")
    before = len(sandbox.gh_log()) if own else 0

    result = sandbox.prepare(sandbox.checkout())

    assert result.returncode == 0, result.stderr
    calls = sandbox.gh_log()[before:]
    assert not any(c.startswith(("pr edit 7", "pr ready 7")) for c in calls)
    expected = "pr edit 1" if own else "pr create"
    assert any(c.startswith(expected) for c in calls)


@pytest.mark.parametrize("state", ["fail", "inconclusive"])
def test_a_later_approval_that_does_not_pass_undoes_ready(prepared, state):
    line = prepared.approval_line()
    assert prepared.approve(prepared.checkout(), line).returncode == 0
    assert prepared.pr("draft") == "false"

    result = prepared.approve(prepared.checkout(), line, smoke=state)

    assert result.returncode != 0, result.stderr
    assert prepared.pr("draft") == "true"


PAID_NOTICE = "provider requests may already have been billed"


@pytest.mark.parametrize("state", ["interrupted", "killed"])
def test_a_cancelled_approved_check_says_money_was_spent(prepared, state):
    result = prepared.approve(
        prepared.checkout(), prepared.approval_line(), smoke=state
    )

    assert result.returncode != 0
    summary = (prepared.root / "summary.md").read_text()
    assert PAID_NOTICE in summary
    assert "no paid request was made" not in summary


@pytest.mark.parametrize("state", ["pass", "fail"])
def test_a_finished_approved_check_has_no_cancel_notice(prepared, state):
    prepared.approve(prepared.checkout(), prepared.approval_line(), smoke=state)

    assert PAID_NOTICE not in (prepared.root / "summary.md").read_text()


def test_a_check_that_breaks_after_its_requests_keeps_the_billing_notice(prepared):
    result = prepared.approve(
        prepared.checkout(), prepared.approval_line(), smoke="broken"
    )

    assert result.returncode == 2
    assert prepared.provider_requests() == 1
    summary = (prepared.root / "summary.md").read_text()
    assert PAID_NOTICE in summary
    assert "no paid request was made" not in summary


def test_a_refused_approval_says_no_request_was_made(prepared):
    comment = prepared.approval_line() + "\nplease go ahead"

    result = prepared.approve(prepared.checkout(), comment)

    assert result.returncode == 2
    summary = (prepared.root / "summary.md").read_text()
    assert "no paid request was made" in summary
    assert PAID_NOTICE not in summary


@pytest.mark.parametrize("failure", ["broken", "edit_error"])
def test_a_later_approval_undoes_ready_even_when_the_step_breaks(prepared, failure):
    line = prepared.approval_line()
    assert prepared.approve(prepared.checkout(), line).returncode == 0
    if failure == "edit_error":
        (prepared.gh_state / "edit_error").write_text("yes")

    result = prepared.approve(
        prepared.checkout(), line, smoke="broken" if failure == "broken" else "fail"
    )

    assert result.returncode != 0
    assert prepared.pr("draft") == "true"


@pytest.mark.parametrize(
    "failure",
    [["edit_error"], ["head_error"], ["view_error"]],
    ids=["body-edit", "head-read", "every-read-after-the-edit"],
)
def test_a_github_call_that_fails_after_a_pass_undoes_ready(prepared, failure):
    line = prepared.approval_line()
    assert prepared.approve(prepared.checkout(), line).returncode == 0
    assert prepared.pr("draft") == "false"
    (prepared.gh_state / "edited").unlink()
    for name in failure:
        (prepared.gh_state / name).write_text("yes")

    result = prepared.approve(prepared.checkout(), line)

    assert result.returncode == EXIT_FAIL, result.stderr
    assert prepared.provider_requests() == 2
    assert prepared.pr("draft") == "true"


@pytest.mark.parametrize(
    ("smoke", "edit_fails"),
    [("pass", True), ("fail", False)],
    ids=["edit-and-undo-after-a-pass", "undo-after-a-fail"],
)
def test_a_refused_undo_says_the_pull_request_may_still_be_ready(
    prepared, smoke, edit_fails
):
    line = prepared.approval_line()
    assert prepared.approve(prepared.checkout(), line).returncode == 0
    (prepared.gh_state / "undo_error").write_text("yes")
    if edit_fails:
        (prepared.gh_state / "edit_error").write_text("yes")

    result = prepared.approve(prepared.checkout(), line, smoke=smoke)

    assert result.returncode == EXIT_FAIL, result.stderr
    assert prepared.pr("draft") == "false"
    assert "::error::" in result.stdout
    summary = (prepared.root / "summary.md").read_text()
    assert "may still be marked ready" in summary


def test_prepare_commits_a_file_under_a_locale_folder(sandbox):
    checkout = sandbox.checkout()
    folder = checkout / "locales" / "sk-SK"
    folder.mkdir(parents=True)
    shutil.copy(checkout / "app.py", folder / "prompts.py")
    sandbox.git("add", "-A", cwd=checkout)
    sandbox.git("commit", "-m", "locale", cwd=checkout)
    sandbox.git("push", "origin", "main", cwd=checkout)

    result = sandbox.prepare(checkout)

    assert result.returncode == 0, result.stderr
    swapped = sandbox.remote_file(BRANCH, "locales/sk-SK/prompts.py")
    assert "gpt-5.6-luna" in swapped
