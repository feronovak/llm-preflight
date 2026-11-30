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
APPROVE_STEP = "Run the approved retirement check"
PREPARE_STEP = "Open or update the retirement fix pull request"

SITECUSTOMIZE = """
import os
from datetime import date

from llm_preflight import cli, retirements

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
cli.today_utc = lambda: date(2026, 11, 20)


def benchmark(config, **kwargs):
    with open(os.environ["CALLS_FILE"], "a") as handle:
        handle.write("request\\n")
    state = os.environ.get("SMOKE_STATE", "pass")
    return {
        "decision": {"state": state, "reason": "canned " + state},
        "models": [{"samples": [{"ok": True, "attempts": 1}, {"ok": True}]}],
    }


cli.run_benchmark = benchmark
cli.load_env_file = lambda path: set()
cli.redact_result = lambda result: result
cli.save_result = lambda result, out: out / "saved.json"
"""

GH_SHIM = """#!{python}
import os
import shutil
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


command = args[:2]
if command == ["repo", "view"]:
    print("main")
elif command == ["pr", "list"]:
    print("1" if (state / "number").exists() else "")
elif command == ["pr", "create"]:
    put("number", "1")
    put("draft", "true")
    put("title", option("--title"))
    shutil.copy(option("--body-file"), state / "body")
elif command == ["pr", "edit"]:
    if option("--title"):
        put("title", option("--title"))
    shutil.copy(option("--body-file"), state / "body")
elif command == ["pr", "ready"]:
    put("draft", "true" if "--undo" in args else "false")
elif command == ["pr", "view"]:
    if option("--json") == "isDraft":
        print(get("draft", "true"))
    else:
        print(get("head", "{branch}") + "\\t" + get("cross", "false") + "\\t"
              + get("pr_state", "OPEN"))
else:
    sys.exit("unexpected gh call: " + " ".join(args))
"""


def _action():
    return (ROOT / "action.yml").read_text()


def _step(name):
    return _action().split(f"- name: {name}\n", 1)[1].split("\n    - ", 1)[0] + "\n"


def _script(name):
    return textwrap.dedent(_step(name).split("run: |\n", 1)[1])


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
        gh.write_text(GH_SHIM.format(python=sys.executable, branch=BRANCH))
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
        base = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("GITHUB_", "RUNNER_"))
        }
        return {
            **base,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "GH_STATE": str(self.gh_state),
            "CALLS_FILE": str(self.calls),
            "GITHUB_STEP_SUMMARY": str(self.root / "summary.md"),
            "RUNNER_TEMP": str(self.root),
            "CONFIG": "benchmark.json",
            "SOURCE": ".",
            "GH_TOKEN": "test-token",
            "REPOSITORY": REPOSITORY,
            **variables,
        }

    def prepare(self, checkout):
        return subprocess.run(
            ["bash", "-e", "-c", _script(PREPARE_STEP)],
            cwd=checkout,
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=120,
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
    ):
        event = {
            "action": action,
            "comment": {
                "body": comment,
                "author_association": association,
                "user": {"login": "maintainer"},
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
            env=self.env(EVENT_PATH=str(path), SMOKE_STATE=smoke, ENV_FILE=env_file),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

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


@pytest.mark.parametrize("state", ["fail", "inconclusive"])
def test_not_passing_check_updates_the_body_and_keeps_the_draft(prepared, state):
    result = prepared.approve(
        prepared.checkout(), prepared.approval_line(), smoke=state
    )

    assert result.returncode in (1, 3), result.stderr
    assert prepared.pr("draft") == "true"
    assert f"**Verdict: {state}**" in prepared.pr("body")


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
        {"pr_state": "CLOSED"},
        {"action": "edited"},
        {"pull_request": False},
    ],
    ids=lambda case: next(iter(case)) + "=" + str(next(iter(case.values()))),
)
def test_action_gate_requires_member_association_and_bot_branch(prepared, case):
    """A valid approval line from the wrong commenter or on the wrong pull request."""
    line = prepared.approval_line()
    for name in ("head", "cross", "pr_state"):
        if name in case:
            (prepared.gh_state / name).write_text(case[name])
    options = {k: v for k, v in case.items() if k not in ("head", "cross", "pr_state")}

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

    result = prepared.prepare(prepared.checkout())

    assert result.returncode == 0, result.stderr
    log = prepared.gh_log()
    assert sum(line.startswith("pr create") for line in log) == 1
    assert sum(line.startswith("pr edit 1") for line in log) == 1
    assert any(line.startswith("pr ready 1") and "--undo" in line for line in log)
    assert prepared.pr("draft") == "true"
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
            timeout=10,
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


def test_retirement_mode_needs_a_package_that_has_the_subcommand(tmp_path):
    script = _script("Check that the package has retirement-pr")
    old = tmp_path / "llm-preflight"
    old.write_text("#!/bin/bash\nexit 2\n")
    old.chmod(0o755)

    refused = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert refused.returncode == 1
    assert "package-version 2.27.0 or later" in refused.stderr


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
