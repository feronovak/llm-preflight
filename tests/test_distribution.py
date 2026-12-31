import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path

import pytest

from llm_preflight import __version__, mcp_schema

ROOT = Path(__file__).parent.parent
# A hang guard, not a speed check: a loaded machine runs a step many times slower.
HANG_GUARD_SECONDS = 600


def test_marketplace_action_defaults_to_no_spend_preflight_checks():
    action = (ROOT / "action.yml").read_text()

    assert "runs:" in action
    assert "using: composite" in action
    assert "run-paid:" in action
    assert 'default: "false"' in action
    assert "--doctor --json" in action
    assert "--pricing-check" in action
    assert "--smoke --dry-run --json" in action
    assert "--smoke --json --no-save" in action


def test_action_is_exercised_with_a_mock_config_and_read_only_permissions():
    workflow = (ROOT / ".github/workflows/action-smoke.yml").read_text()

    assert "contents: read" in workflow
    assert "uses: ./" in workflow
    assert "examples/starter/mock-benchmark.json" in workflow
    assert "run-paid" not in workflow


def test_action_smoke_takes_the_package_version_from_the_action_default():
    workflow = (ROOT / ".github/workflows/action-smoke.yml").read_text()
    code = "\n".join(line.split("#", 1)[0] for line in workflow.splitlines())

    assert "uses: ./" in code
    assert "package-version" not in code
    assert "llm-preflight==" not in code
    assert not re.search(r"\d+\.\d+\.\d+", code)


def test_marketplace_action_installs_the_latest_published_package():
    action = (ROOT / "action.yml").read_text()

    assert 'default: "2.34.1"' in action
    assert 'python -m pip install "llm-preflight==${version}"' in action
    assert "sleep 20" in action


def test_marketplace_action_passes_package_version_through_environment():
    action = (ROOT / "action.yml").read_text()
    install_step = action.split("name: Install LLM Preflight", 1)[1].split(
        "    - name:", 1
    )[0]

    assert "PACKAGE_VERSION: ${{ inputs.package-version }}" in install_step
    script = install_step.split("run: |", 1)[1]
    assert "${{ inputs.package-version }}" not in script
    assert 'version="$PACKAGE_VERSION"' in script


def test_issue_forms_and_comparison_page_keep_reporting_safe_and_scoped():
    provider = (ROOT / ".github/ISSUE_TEMPLATE/provider-breakage.yml").read_text()
    pricing = (ROOT / ".github/ISSUE_TEMPLATE/pricing-drift.yml").read_text()
    comparison = (ROOT / "docs/product/when-to-use.md").read_text()

    for form in (provider, pricing):
        assert "Do not include API keys" in form
        assert "private prompts" in form
        assert "validation" in form
    assert "evaluation suite" in comparison
    assert "observability platform" in comparison
    assert "provider CLI" in comparison
    assert "not a universal ranking" in comparison
    assert "NORTH_STAR.md" not in comparison
    assert "../reference/decision.md" in comparison


def test_mcp_registry_manifest_and_plugin_keep_discovery_local_and_safe():
    manifest = json.loads((ROOT / "server.json").read_text())
    plugin = json.loads(
        (ROOT / "plugins/llm-preflight/.codex-plugin/plugin.json").read_text()
    )
    skill = (ROOT / "plugins/llm-preflight/skills/llm-preflight/SKILL.md").read_text()
    readme = (ROOT / "README.md").read_text()

    assert manifest["name"] == "io.github.feronovak/llm-preflight"
    assert manifest["version"] == __version__
    assert manifest["packages"] == [
        {
            "registryType": "pypi",
            "identifier": "llm-preflight",
            "version": __version__,
            "transport": {"type": "stdio"},
            "packageArguments": [
                {"type": "positional", "value": "mcp"},
                {
                    "type": "named",
                    "name": "--workspace",
                    "value": "{workspace_path}",
                    "description": (
                        "Absolute path to the repository that the server may read; "
                        "a live paid run also writes its result to results/ inside it."
                    ),
                    "isRequired": True,
                    "format": "filepath",
                    "variables": {
                        "workspace_path": {
                            "description": (
                                "Absolute path to the repository that the server may read; "
                                "a live paid run also writes its result to results/ inside it."
                            ),
                            "isRequired": True,
                            "format": "filepath",
                            "placeholder": "/absolute/path/to/repository",
                        }
                    },
                },
            ],
        }
    ]
    assert "<!-- mcp-name: io.github.feronovak/llm-preflight -->" in readme
    assert plugin["name"] == "llm-preflight"
    assert plugin["version"] == __version__
    assert plugin["skills"] == "./skills/"
    assert "dry_run_plan" in skill
    assert "confirm_paid_run: true" in skill
    assert "must not infer approval" in skill


def _registry_derived_argv(workspace, equals_form):
    package = json.loads((ROOT / "server.json").read_text())["packages"][0]
    entry = re.search(
        rf'^{re.escape(package["identifier"])} = "([^"]+)"$',
        (ROOT / "pyproject.toml").read_text(),
        re.MULTILINE,
    )
    assert entry and entry.group(1) == "llm_preflight.__main__:main"
    inputs = {"workspace_path": str(workspace)}
    arguments = []
    for argument in package["packageArguments"]:
        value = argument["value"].format_map(inputs)
        if argument["type"] == "named" and equals_form:
            arguments.append(f"{argument['name']}={value}")
            continue
        if argument["type"] == "named":
            arguments.append(argument["name"])
        arguments.append(value)
    return [sys.executable, "-m", "llm_preflight", *arguments]


@pytest.mark.parametrize("equals_form", [False, True])
@pytest.mark.parametrize("workspace_name", ["workspace", "pracovný priestor"])
def test_registry_derived_command_starts_the_mcp_server(
    tmp_path, workspace_name, equals_form
):
    workspace = tmp_path / workspace_name
    workspace.mkdir()
    (workspace / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "Reply with ok.",
                "validation": {"exact": "ok"},
                "models": [
                    {
                        "name": "local",
                        "provider": "mock",
                        "model": "local",
                        "response": "ok",
                    }
                ],
                "repetitions": 1,
                "warmups": 0,
            }
        )
    )
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "dry_run_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
    ]
    result = subprocess.run(
        _registry_derived_argv(workspace, equals_form),
        input="".join(json.dumps(request) + "\n" for request in requests),
        capture_output=True,
        text=True,
        check=False,
        timeout=HANG_GUARD_SECONDS,
        encoding="utf-8",
    )

    assert result.returncode == 0, result.stderr
    responses = [json.loads(line) for line in result.stdout.splitlines()]
    assert {tool["name"] for tool in responses[1]["result"]["tools"]} == {
        "audit_source",
        "validate_config",
        "dry_run_plan",
        "run_preflight",
        "diff_baseline",
        "verify",
        "gate",
        "migrate_plan",
        "draft_contract",
    }
    plan = responses[2]["result"]["structuredContent"]
    assert plan["ok"] is True
    assert plan["requests"] == 1


def test_registry_manifest_requires_a_workspace_directory():
    package = json.loads((ROOT / "server.json").read_text())["packages"][0]
    workspace = package["packageArguments"][1]["variables"]["workspace_path"]

    assert workspace["isRequired"] is True
    assert workspace["format"] == "filepath"
    assert "default" not in workspace


def test_testpypi_clean_install_exercises_the_mcp_no_spend_handshake():
    workflow = (ROOT / ".github/workflows/testpypi.yml").read_text()

    assert "llm-preflight-mcp --workspace" in workflow
    assert "llm-preflight mcp --workspace" in workflow
    assert '"method":"initialize"' in workflow
    assert '"method":"resources/read"' in workflow
    assert "safe-workflow" in workflow
    assert "confirm_paid_run" not in workflow


def test_testpypi_compares_the_names_of_the_mcp_tools_the_server_has():
    workflow = (ROOT / ".github/workflows/testpypi.yml").read_text()

    expected = re.search(r'expected = set\("([a-z_ ]+)"\.split\(\)\)', workflow)

    assert expected is not None
    assert set(expected.group(1).split()) == {
        tool["name"] for tool in mcp_schema.tools()
    }
    assert '{tool["name"] for tool in rows[1]["result"]["tools"]}' in workflow


def test_testpypi_install_wait_tolerates_propagation_and_stops_at_its_bound(tmp_path):
    workflow = (ROOT / ".github/workflows/testpypi.yml").read_text()
    install = workflow.split(
        "name: Wait for TestPyPI and install the published package", 1
    )[1]
    script = textwrap.dedent(
        install.split("run: |\n", 1)[1].split("      - name:", 1)[0]
    )
    bin_dir = tmp_path / ".testpypi-venv/bin"
    bin_dir.mkdir(parents=True)
    pip = bin_dir / "pip"
    pip.write_text(
        "#!/bin/bash\n"
        'count=0; test ! -f "$COUNTER" || read -r count < "$COUNTER"\n'
        'count=$((count + 1)); echo "$count" > "$COUNTER"\n'
        'test "$count" -eq "$SUCCEED_ON"\n'
    )
    pip.chmod(0o755)
    sleep = bin_dir / "sleep"
    sleep.write_text('#!/bin/bash\necho "$1" >> "$SLEEPS"\n')
    sleep.chmod(0o755)
    for success_on, attempts, expected in ((1, 1, 0), (36, 36, 0), (0, 40, 1)):
        counter = tmp_path / f"count-{success_on}"
        sleeps = tmp_path / f"sleeps-{success_on}"
        result = subprocess.run(
            ["bash", "-e", "-c", script],
            cwd=tmp_path,
            capture_output=True,
            env={
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "COUNTER": str(counter),
                "SLEEPS": str(sleeps),
                "SUCCEED_ON": str(success_on),
                "VERSION": "2.22.1",
            },
            timeout=HANG_GUARD_SECONDS,
            check=False,
        )
        assert result.returncode == expected, result.stderr
        assert int(counter.read_text()) == attempts
        waits = sleeps.read_text().splitlines() if sleeps.exists() else []
        assert waits == ["15"] * (attempts - 1)


def _action_step(action, name):
    """The YAML of one composite step, from its name to the next step."""
    return action.split(f"- name: {name}\n", 1)[1].split("\n    - ", 1)[0] + "\n"


def _action_script(action, name):
    return textwrap.dedent(_action_step(action, name).split("run: |\n", 1)[1])


def test_action_proof_of_preflight_inputs_are_off_by_default():
    action = (ROOT / "action.yml").read_text()
    inputs = action.split("inputs:\n", 1)[1].split("\nruns:", 1)[0]

    for name in ("attest", "sign"):
        block = re.search(rf"^  {name}:\n((?:    .*\n)+)", inputs, re.MULTILINE)
        assert block is not None, name
        assert '    required: false\n    default: "false"\n' in block.group(1)
    check = _action_step(action, "Check proof-of-preflight inputs")
    assert "if: ${{ inputs.attest == 'true' || inputs.sign == 'true' }}" in check
    assert action.index("Check proof-of-preflight inputs") < action.index(
        "Install LLM Preflight"
    )
    upload = _action_step(action, "Upload the preflight record")
    link = _action_step(action, "Link the preflight record in the job summary")
    sign = _action_step(action, "Sign the preflight record")
    assert "if: ${{ !cancelled() && steps.paid.outputs.record != '' }}" in upload
    assert "steps.record.outputs.artifact-url != ''" in link
    assert "inputs.sign == 'true' && steps.paid.outputs.predicate != ''" in sign
    paid = _action_step(action, "Run explicitly authorized paid smoke")
    assert "id: paid" in paid
    for script_name in (
        "Check proof-of-preflight inputs",
        "Run explicitly authorized paid smoke",
        "Link the preflight record in the job summary",
    ):
        script = _action_script(action, script_name)
        assert "${{" not in script, script_name


def test_action_pins_the_upload_and_signing_actions_and_the_predicate_type():
    action = (ROOT / "action.yml").read_text()
    upload = _action_step(action, "Upload the preflight record")
    sign = _action_step(action, "Sign the preflight record")

    assert (
        "uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4"
        in upload
    )
    assert "name: llm-preflight-record\n" in upload
    assert "path: ${{ steps.paid.outputs.record-dir }}" in upload
    assert "uses: actions/attest@1e69f48acb82d1966a394da916b4c1698aa569d6 # v4" in sign
    assert "subject-path: ${{ steps.paid.outputs.record }}" in sign
    assert "predicate-type: https://in-toto.io/attestation/test-result/v0.1" in sign
    assert "predicate-path: ${{ steps.paid.outputs.predicate }}" in sign
    sign_input = action.split("  sign:\n", 1)[1].split("\n  run", 1)[0]
    assert "id-token: write" in sign_input and "attestations: write" in sign_input


# A GitHub Actions run of the record workflow in acme/app.
ACTIONS_RUN = {
    "GITHUB_REPOSITORY": "acme/app",
    "GITHUB_WORKFLOW": "LLM preflight record",
    "GITHUB_RUN_ID": "4425592351",
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_SHA": "d20ace7968ba43c0219f62d71334c1095bab1602",
    "GITHUB_SERVER_URL": "https://github.com",
}
# A priced custom route outside the retirement snapshot, so its pass does not
# depend on the day the suite runs.
LIVE_CONFIG = {
    "name": "support-routing",
    "prompt": "Reply with ok.",
    "validation": {"exact": "ok"},
    "models": [
        {
            "name": "acme",
            "provider": "openai_compatible",
            "base_url": "https://llm.example.com/v1",
            "api_key_env": "ACME_API_KEY",
            "model": "acme-chat-1",
            "input_cost_per_million": 1,
            "output_cost_per_million": 2,
        }
    ],
    "repetitions": 1,
    "warmups": 0,
    "save_responses": False,
}
# A deterministic OpenAI-compatible stream in place of the network, patched
# where tests/test_clients.py patches it; no request leaves the machine.
FAKE_TRANSPORT = """\
import json

import llm_preflight.transport
import llm_preflight.security

EVENTS = [
    {"model": "acme-chat-1-2026-09", "choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
    {
        "model": "acme-chat-1-2026-09",
        "choices": [],
        "usage": {"prompt_tokens": 9, "completion_tokens": 1},
    },
]


class Stream:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def readline(self, size=-1):
        self._lines = getattr(self, "_lines", None) or iter(self)
        return next(self._lines, b"")

    def __iter__(self):
        lines = [f"data: {json.dumps(event)}\\n".encode() for event in EVENTS]
        return iter([*lines, b"data: [DONE]\\n"])


llm_preflight.security.socket.getaddrinfo = lambda *args, **kwargs: [
    (2, 1, 6, "", ("8.8.8.8", 443))
]
llm_preflight.transport.open_public_url = lambda request, timeout: Stream()
"""


def _run_action_script(tmp_path, script, *, config=None, transport=False, **variables):
    """Run an action script with llm-preflight from source, against the mock
    starter or `config`; `transport` answers provider requests offline."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    command = bin_dir / "llm-preflight"
    if transport:
        (tmp_path / "transport").mkdir(exist_ok=True)
        (tmp_path / "transport/fake_transport.py").write_text(FAKE_TRANSPORT)
        command.write_text(
            f'#!/bin/bash\nPYTHONPATH="{ROOT}:{tmp_path / "transport"}" exec '
            f'"{sys.executable}" -c "import fake_transport, runpy; '
            "runpy.run_module('llm_preflight', run_name='__main__', alter_sys=True)\" "
            '"$@"\n'
        )
    else:
        command.write_text(
            f'#!/bin/bash\nPYTHONPATH="{ROOT}" exec "{sys.executable}" '
            '-m llm_preflight "$@"\n'
        )
    command.chmod(0o755)
    python = bin_dir / "python"
    if not python.exists():
        python.symlink_to(sys.executable)
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    (workspace / "benchmark.json").write_text(
        json.dumps(config)
        if config is not None
        else (ROOT / "examples/starter/mock-benchmark.json").read_text()
    )
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir(exist_ok=True)
    files = {name: tmp_path / name for name in ("summary.md", "output.txt")}
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GITHUB_", "RUNNER_"))
    }
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=workspace,
        capture_output=True,
        text=True,
        env={
            **environment,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CONFIG": "benchmark.json",
            "ENV_FILE": "",
            "GITHUB_ACTION_PATH": str(ROOT),
            "GITHUB_STEP_SUMMARY": str(files["summary.md"]),
            "GITHUB_OUTPUT": str(files["output.txt"]),
            "RUNNER_TEMP": str(runner_temp),
            **variables,
        },
        timeout=HANG_GUARD_SECONDS,
        check=False,
    )
    outputs = dict(
        line.split("=", 1)
        for line in (
            files["output.txt"].read_text().splitlines()
            if files["output.txt"].exists()
            else []
        )
    )
    return result, outputs, runner_temp


# Files a pull request's head could add to the checkout the Action runs in.
PLANTED = (
    "json.py",
    "pip/__init__.py",
    "pip/__main__.py",
    "llm_preflight/__init__.py",
    "llm_preflight/__main__.py",
)
# The job env a caller may set; every entry puts the checkout on the import path.
CHECKOUT_PYTHONPATH = ".:src"
needs_safe_path = pytest.mark.skipif(
    sys.version_info < (3, 11),
    reason="PREFL-817: PYTHONSAFEPATH needs Python 3.11; the Action runs 3.13",
)


def _plant(workspace):
    marker = workspace.parent / "planted-ran"
    for name in PLANTED:
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"open({str(marker)!r}, 'a').write({name!r} + '\\n')\nraise SystemExit(97)\n"
        )
    return marker


def _python_env(action, name):
    """The Python variables a step declares; they override the job's."""
    return dict(
        re.findall(
            r'^        (PYTHON\w+): "(.*)"$', _action_step(action, name), re.MULTILINE
        )
    )


def test_every_action_step_that_runs_python_keeps_the_checkout_off_the_path():
    action = (ROOT / "action.yml").read_text()
    names = [
        name
        for name in re.findall(r"^    - name: (.+)$", action, re.MULTILINE)
        if "run: |\n" in _action_step(action, name)
        and re.search(
            r"^\s*[^#]*(\bpython\b|\bllm-preflight (?=[\"$r]))",
            _action_script(action, name),
            re.MULTILINE,
        )
    ]

    assert "Install LLM Preflight" in names
    for name in names:
        assert _python_env(action, name) == {
            "PYTHONSAFEPATH": "1",
            "PYTHONPATH": "",
        }, name


@needs_safe_path
@pytest.mark.parametrize(
    "name",
    [
        "Install LLM Preflight",
        "Check that the package has retirement-pr",
        "Run no-spend preflight checks",
        "Run explicitly authorized paid smoke",
    ],
)
def test_action_steps_never_run_python_from_the_checkout(tmp_path, name):
    action = (ROOT / "action.yml").read_text()
    (tmp_path / "bin").mkdir()
    sleep = tmp_path / "bin/sleep"
    sleep.write_text("#!/bin/bash\n")
    sleep.chmod(0o755)
    # One install attempt proves the point; the step's 30 pip runs can outlast
    # the hang guard on a busy machine.
    seq = tmp_path / "bin/seq"
    seq.write_text("#!/bin/bash\necho 1\n")
    seq.chmod(0o755)
    (tmp_path / "workspace").mkdir()
    marker = _plant(tmp_path / "workspace")

    result, _, _ = _run_action_script(
        tmp_path,
        _action_script(action, name),
        **{
            "PYTHONPATH": CHECKOUT_PYTHONPATH,
            "PACKAGE_VERSION": "0.0.0",
            "PIP_NO_INDEX": "1",
            "ATTEST": "true",
            "SIGN": "true",
            **_python_env(action, name),
        },
    )

    assert not marker.exists(), marker.read_text()
    assert result.returncode != 97, result.stderr


def test_action_paid_smoke_with_attest_off_writes_no_record(tmp_path):
    action = (ROOT / "action.yml").read_text()
    script = _action_script(action, "Run explicitly authorized paid smoke")

    result, outputs, runner_temp = _run_action_script(
        tmp_path, script, ATTEST="false", SIGN="false"
    )

    assert result.returncode == 3, result.stderr  # the mock run is inconclusive
    assert outputs == {}
    assert list(runner_temp.iterdir()) == []
    assert "## LLM Preflight" in (tmp_path / "summary.md").read_text()


def test_action_paid_smoke_with_attest_writes_the_record_and_predicate(tmp_path):
    action = (ROOT / "action.yml").read_text()
    script = _action_script(action, "Run explicitly authorized paid smoke")

    result, outputs, runner_temp = _run_action_script(
        tmp_path, script, ATTEST="true", SIGN="true"
    )

    assert result.returncode == 3, result.stderr  # the run's exit code is kept
    record_dir = runner_temp / "llm-preflight-record"
    assert outputs["record-dir"] == str(record_dir)
    assert sorted(path.name for path in record_dir.iterdir()) == [
        "llm-preflight-result.preflight.json",
    ]
    record = json.loads(Path(outputs["record"]).read_text())
    assert record["predicate"]["result"] == "WARNED"
    assert [subject["name"] for subject in record["subject"]] == [
        "benchmark.json",
        "llm-preflight-result.json",
    ]
    assert json.loads(Path(outputs["predicate"]).read_text()) == record["predicate"]
    assert not Path(outputs["predicate"]).is_relative_to(record_dir)


@pytest.mark.parametrize("blocked", ["record-already-there", "record-dir-is-a-file"])
def test_action_attest_that_cannot_write_its_record_spends_nothing(tmp_path, blocked):
    action = (ROOT / "action.yml").read_text()
    script = _action_script(action, "Run explicitly authorized paid smoke")
    calls = tmp_path / "calls"
    counted = (
        f'llm-preflight() {{ echo "$*" >> "{calls}"; command llm-preflight "$@"; }}\n'
        + script
    )
    record_dir = tmp_path / "runner/llm-preflight-record"
    if blocked == "record-already-there":
        _run_action_script(tmp_path, script, ATTEST="true", SIGN="false")
        record = record_dir / "llm-preflight-result.preflight.json"
        first = record.read_bytes()
        (tmp_path / "output.txt").unlink()
    else:
        record_dir.parent.mkdir()
        record_dir.write_text("")

    result, outputs, _ = _run_action_script(
        tmp_path, counted, ATTEST="true", SIGN="false"
    )

    assert result.returncode == 2, result.stderr
    assert not calls.exists(), calls.read_text()
    assert outputs == {}
    assert "no paid request was made" in (tmp_path / "summary.md").read_text()
    if blocked == "record-already-there":
        assert record.read_bytes() == first


def test_action_paid_smoke_with_attest_refused_after_the_smoke_exits_2(tmp_path):
    action = (ROOT / "action.yml").read_text()
    script = _action_script(action, "Run explicitly authorized paid smoke")
    # The smoke passes, then its config is edited, so attest refuses the result.
    edited = json.dumps({**LIVE_CONFIG, "validation": {"exact": "ok."}})
    smoke_status = tmp_path / "smoke-status"
    edited_after_smoke = (
        "llm-preflight() { local status=0; "
        'command llm-preflight "$@" || status=$?; '
        f'echo "$status" > "{smoke_status}"; '
        f'printf %s {shlex.quote(edited)} > "$CONFIG"; return "$status"; }}\n'
    ) + script

    result, outputs, runner_temp = _run_action_script(
        tmp_path,
        edited_after_smoke,
        config=LIVE_CONFIG,
        transport=True,
        ATTEST="true",
        SIGN="true",
        ACME_API_KEY="sk-synthetic-secret",
    )

    # The smoke itself passed, so the 2 is the refusal's.
    assert smoke_status.read_text() == "0\n"
    assert result.returncode == 2, result.stderr
    assert "the result did not run" in result.stderr
    assert outputs == {}
    assert [path for path in runner_temp.rglob("*") if path.is_file()] == []


def test_action_attest_without_signing_writes_no_predicate(tmp_path):
    action = (ROOT / "action.yml").read_text()
    script = _action_script(action, "Run explicitly authorized paid smoke")

    _, outputs, _ = _run_action_script(tmp_path, script, ATTEST="true", SIGN="false")

    assert set(outputs) == {"record", "record-dir", "record-digest"}
    digest = hashlib.sha256(Path(outputs["record"]).read_bytes()).hexdigest()
    assert outputs["record-digest"] == digest[:12]


def test_action_refuses_sign_without_attest_and_attest_without_a_paid_run(tmp_path):
    action = (ROOT / "action.yml").read_text()
    script = _action_script(action, "Check proof-of-preflight inputs")

    def check(**variables):
        result = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            env={**os.environ, **variables},
            timeout=HANG_GUARD_SECONDS,
            check=False,
        )
        return result.returncode, result.stderr

    assert check(RUN_PAID="true", ATTEST="true") == (0, "")
    code, err = check(RUN_PAID="false", ATTEST="true")
    assert code == 1 and 'run-paid: "true"' in err
    code, err = check(RUN_PAID="true", ATTEST="false")
    assert code == 1 and 'attest: "true"' in err


def _documented_gate(tmp_path, **variables):
    """Run the Gate step of the documented pull-request workflow in the
    workspace, on the records the download step left in `records`."""
    ci = (ROOT / "docs/automation/ci.md").read_text()
    workflow = ci.split("## Proof-of-preflight gate", 1)[1].split("```yaml\n", 1)[1]
    step = workflow.split("```", 1)[0].split("      - name: Gate\n", 1)[1]
    run = step.split("        run: |\n", 1)[1].splitlines()
    script = "\n".join(
        line[10:] for line in run if line.startswith(" " * 10) or not line
    )
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GITHUB_", "RUNNER_"))
    }
    return subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path / "workspace",
        capture_output=True,
        text=True,
        env={
            **environment,
            "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
            **variables,
        },
        timeout=HANG_GUARD_SECONDS,
        check=False,
    )


def _download_records(outputs, tmp_path):
    """What the documented download step leaves: the artifact in `records`."""
    records = tmp_path / "workspace/records"
    shutil.rmtree(records, ignore_errors=True)
    shutil.copytree(outputs["record-dir"], records)


def test_documented_gate_passes_on_the_record_the_action_wrote_and_only_then(
    tmp_path,
):
    action = (ROOT / "action.yml").read_text()
    script = _action_script(action, "Run explicitly authorized paid smoke")

    result, outputs, _ = _run_action_script(
        tmp_path,
        script,
        config=LIVE_CONFIG,
        transport=True,
        ATTEST="true",
        SIGN="false",
        ACME_API_KEY="sk-synthetic-secret",
        **ACTIONS_RUN,
    )

    assert result.returncode == 0, result.stderr
    record = json.loads(Path(outputs["record"]).read_text())
    evidence = next(
        item["annotations"]
        for item in record["predicate"]["configuration"]
        if item["name"] == "llm-preflight/evidence"
    )
    assert record["predicate"]["result"] == "PASSED"
    # The Action runs one --smoke repetition, and the documented gate says so.
    assert evidence["selection"] == {
        "prompt": None,
        "tests": None,
        "environment": None,
        "migrationCheck": False,
        "smoke": True,
        "repetitions": 1,
    }
    assert evidence["ci"] == {
        "repository": "acme/app",
        "workflow": "LLM preflight record",
        "runId": "4425592351",
        "runAttempt": "1",
        "commit": "d20ace7968ba43c0219f62d71334c1095bab1602",
        "serverUrl": "https://github.com",
    }
    _download_records(outputs, tmp_path)

    gate = _documented_gate(tmp_path, **ACTIONS_RUN)

    assert gate.returncode == 0, gate.stdout + gate.stderr
    assert gate.stdout.startswith("Gate: pass")
    assert "answered as acme-chat-1-2026-09" in gate.stdout

    other = _documented_gate(tmp_path, **{**ACTIONS_RUN, "GITHUB_REPOSITORY": "a/b"})
    assert other.returncode == 1
    assert "comes from acme/app on https://github.com, not a/b" in other.stdout

    config = tmp_path / "workspace/benchmark.json"
    config.write_text(json.dumps({**LIVE_CONFIG, "validation": {"exact": "ok."}}))
    changed = _documented_gate(tmp_path, **ACTIONS_RUN)

    assert changed.returncode == 1
    assert changed.stdout.startswith("Gate: blocked")
    assert "different contract" in changed.stdout


def test_documented_gate_passes_for_a_repository_whose_name_looks_like_a_key(
    tmp_path,
):
    """`sk-web` reads like an OpenAI key to the redactor; the run identity is
    a name, so the Action's record keeps it and that repository's gate passes."""
    run = {**ACTIONS_RUN, "GITHUB_REPOSITORY": "ringier/aktuality-sk-web"}
    action = (ROOT / "action.yml").read_text()
    script = _action_script(action, "Run explicitly authorized paid smoke")

    result, outputs, _ = _run_action_script(
        tmp_path,
        script,
        config=LIVE_CONFIG,
        transport=True,
        ATTEST="true",
        SIGN="false",
        ACME_API_KEY="sk-synthetic-secret",
        **run,
    )

    assert result.returncode == 0, result.stderr
    record = json.loads(Path(outputs["record"]).read_text())
    assert record["predicate"]["url"].startswith(
        "https://github.com/ringier/aktuality-sk-web/actions/runs/"
    )
    _download_records(outputs, tmp_path)

    gate = _documented_gate(tmp_path, **run)

    assert gate.returncode == 0, gate.stdout + gate.stderr
    assert gate.stdout.startswith("Gate: pass")


# What an older installed package's result looks like to a newer attest: its
# routes hash differently, and before 2.22.0 it recorded no selection or run.
OLDER_PACKAGE = """
import json, sys
from llm_preflight.contracts import value_fingerprint

result = json.load(sys.stdin)
evidence = result["provenance"]
del evidence["evidence_sha256"]
evidence["routes_sha256"] = "0" * 64
evidence["evidence_sha256"] = value_fingerprint(evidence)
for key in ("selection", "selection_sha256", "ci"):
    result.pop(key, None)
print(json.dumps(result))
"""


def test_action_attests_the_result_of_an_older_package(tmp_path):
    action = (ROOT / "action.yml").read_text()
    older = tmp_path / "older.py"
    older.write_text(OLDER_PACKAGE)
    script = (
        'llm-preflight() { command llm-preflight "$@" | '
        f'PYTHONPATH="{ROOT}" "{sys.executable}" "{older}"; }}\n'
    ) + _action_script(action, "Run explicitly authorized paid smoke")

    result, outputs, _ = _run_action_script(
        tmp_path, script, ATTEST="true", SIGN="false", **ACTIONS_RUN
    )

    assert "record" in outputs, result.stderr
    record = json.loads(Path(outputs["record"]).read_text())
    assert "url" not in record["predicate"]


def test_action_attests_under_a_path_that_looks_like_a_key(tmp_path):
    """A result stores `.../aktuality-sk-web/...` with the key-like part masked."""
    root = tmp_path / "aktuality-sk-web"
    root.mkdir()
    action = (ROOT / "action.yml").read_text()
    script = _action_script(action, "Run explicitly authorized paid smoke")

    result, outputs, _ = _run_action_script(root, script, ATTEST="true", SIGN="false")

    assert "record" in outputs, result.stderr
    record = json.loads(Path(outputs["record"]).read_text())
    assert record["subject"][0]["name"] == "benchmark.json"


def test_documented_gate_decides_on_the_mock_record_the_action_wrote(tmp_path):
    action = (ROOT / "action.yml").read_text()
    script = _action_script(action, "Run explicitly authorized paid smoke")

    _, outputs, _ = _run_action_script(
        tmp_path, script, ATTEST="true", SIGN="false", **ACTIONS_RUN
    )
    _download_records(outputs, tmp_path)

    gate = _documented_gate(tmp_path, **ACTIONS_RUN)

    # The record matches the selection, contract, routes and repository, so
    # the gate decides on it; a mock run is inconclusive and never passes.
    assert gate.returncode == 1, gate.stdout + gate.stderr
    assert "The latest record for this contract (run 4425592351" in gate.stdout
    assert "is WARNED" in gate.stdout


def test_current_published_package_pins_are_2_23_1():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    assert 'default: "2.34.1"' in (root / "action.yml").read_text()
    assert (
        "llm-preflight==2.34.1"
        in (root / "examples/github-actions/preflight.yml").read_text()
    )


_PIN_PATTERNS = (
    r"llm-preflight==(\d+\.\d+\.\d+)",
    r"feronovak/llm-preflight@[0-9a-f]{40} # v(\d+\.\d+\.\d+)",
    r'package-version: "(\d+\.\d+\.\d+)"',
)
_PIN_ROOTS = ("examples", "docs", "README.md")
# This page names an older version on purpose (a past measured run).
_HISTORY_PAGES = {"docs/guides/observed-model-comparison.md"}


def _published_version() -> str:
    match = re.search(
        r'package-version:\n(?:.*\n)*?    default: "([^"]+)"',
        (ROOT / "action.yml").read_text(),
    )
    assert match
    return match.group(1)


def _pinned_versions(path: Path) -> list[str]:
    text = path.read_text()
    return [v for pattern in _PIN_PATTERNS for v in re.findall(pattern, text)]


def _pin_site_files() -> list[Path]:
    files = []
    for name in _PIN_ROOTS:
        base = ROOT / name
        found = [base] if base.is_file() else sorted(base.rglob("*"))
        files += [f for f in found if f.suffix in {".md", ".yml"}]
    return files


def test_every_published_version_pin_matches_action_default():
    version = _published_version()
    stale = {}
    for path in _pin_site_files():
        name = str(path.relative_to(ROOT))
        wrong = set(_pinned_versions(path)) - {version}
        if wrong and name not in _HISTORY_PAGES:
            stale[name] = sorted(wrong)
    assert stale == {}


def test_action_is_pinned_by_commit_sha_with_tag_comment():
    version = _published_version()
    shas = set()
    for path in _pin_site_files():
        name = str(path.relative_to(ROOT))
        for line in path.read_text().splitlines():
            if "uses: feronovak/llm-preflight@" not in line or name in _HISTORY_PAGES:
                continue
            match = re.search(r"@([0-9a-f]{40}) # v(\d+\.\d+\.\d+)$", line)
            assert match, f"{name}: {line.strip()}"
            assert match.group(2) == version, f"{name}: {line.strip()}"
            shas.add(match.group(1))
    assert len(shas) == 1


def test_releases_page_names_every_pin_site():
    page = (ROOT / "docs/development/releases.md").read_text()
    sites = [
        str(path.relative_to(ROOT))
        for path in _pin_site_files()
        if _pinned_versions(path)
    ]
    assert sites
    missing = [s for s in sites if f"`{s}`" not in page]
    assert missing == []


PAID_NOTICE = "provider requests may already have been billed"


def _paid_step_with_command(tmp_path, body):
    """Run the paid smoke step against a stand-in `llm-preflight`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    command = bin_dir / "llm-preflight"
    command.write_text(f"#!/bin/bash\n{body}\n")
    command.chmod(0o755)
    summary = tmp_path / "summary.md"
    script = _action_script(
        (ROOT / "action.yml").read_text(), "Run explicitly authorized paid smoke"
    )
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "CONFIG": "benchmark.json",
            "ENV_FILE": "",
            "ATTEST": "false",
            "SIGN": "false",
            "GITHUB_ACTION_PATH": str(ROOT),
            "GITHUB_STEP_SUMMARY": str(summary),
        },
        timeout=HANG_GUARD_SECONDS,
        check=False,
    )
    return result, summary.read_text() if summary.exists() else ""


@pytest.mark.parametrize(
    "body",
    ["kill -9 $PPID", "exit 130", "kill -TERM $$"],
    ids=["shell-killed", "interrupted", "terminated"],
)
def test_action_cancelled_paid_smoke_says_money_was_spent(tmp_path, body):
    result, summary = _paid_step_with_command(tmp_path, body)

    assert result.returncode != 0
    assert PAID_NOTICE in summary


def test_action_finished_paid_smoke_has_no_cancel_notice(tmp_path):
    action = (ROOT / "action.yml").read_text()
    script = _action_script(action, "Run explicitly authorized paid smoke")

    _run_action_script(tmp_path, script, ATTEST="false", SIGN="false")

    assert PAID_NOTICE not in (tmp_path / "summary.md").read_text()


def test_action_refused_paid_smoke_has_no_cancel_notice(tmp_path):
    _, summary = _paid_step_with_command(tmp_path, "exit 2")

    assert PAID_NOTICE not in summary


def test_action_artifact_name_is_one_per_job_and_keeps_the_first_name():
    """Gate workflows download `llm-preflight-record`, so the first upload of a
    run keeps it; a job that finds it taken uploads under its own name."""
    action = (ROOT / "action.yml").read_text()
    first = _action_step(action, "Upload the preflight record")
    second = _action_step(action, "Upload the preflight record under the job's name")
    link = _action_step(action, "Link the preflight record in the job summary")

    assert "name: llm-preflight-record\n" in first
    assert "continue-on-error: true" in first
    assert "steps.record.outcome == 'failure'" in second
    assert "continue-on-error" not in second
    assert (
        "name: llm-preflight-record-${{ github.job }}-"
        "${{ strategy.job-index }}-${{ github.run_attempt }}-"
        "${{ steps.paid.outputs.record-digest }}\n"
    ) in second
    assert "steps.record-job.outputs.artifact-url" in link


def test_documented_gate_downloads_every_jobs_record(tmp_path):
    """A re-run job lists `llm-preflight-record` a second time in its run."""
    ci = (ROOT / "docs/automation/ci.md").read_text()
    gate = ci.split("## Proof-of-preflight gate", 1)[1].split("```yaml\n", 1)[1]
    step = gate.split("- name: Download the records", 1)[1]
    step = step.split("\n      # Optional", 1)[0]
    script = textwrap.dedent(step.split("run: |\n", 1)[1])
    name = "llm-preflight-record"
    listed = [
        (11, name, False),
        (12, name, False),
        (13, f"{name}-b-0-1-abc", False),
        (14, name, True),
        (15, "other", False),
    ]
    (tmp_path / "artifacts.json").write_text(
        json.dumps(
            {"artifacts": [{"id": i, "name": n, "expired": e} for i, n, e in listed]}
        )
    )
    (tmp_path / "served").mkdir()
    for number, _, _ in listed:
        with zipfile.ZipFile(tmp_path / f"served/{number}.zip", "w") as archive:
            archive.writestr("llm-preflight-result.preflight.json", str(number))
    stub = tmp_path / "gh"
    stub.write_text(
        "#!/bin/bash\n"
        'case "$1 $2" in\n'
        '  "run list") case "$*" in *"--event push"*) echo 5 ;; esac ;;\n'
        '  "api "*/zip) id="${2%/zip}"; cat "served/${id##*/}.zip" ;;\n'
        '  "api "*) jq -r "${@: -1}" artifacts.json ;;\n'
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    stub.chmod(0o755)

    result = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "acme/app",
            "RUNNER_TEMP": str(tmp_path),
        },
        timeout=HANG_GUARD_SECONDS,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    records = tmp_path.glob("records/*/*.preflight.json")
    assert sorted(record.read_text() for record in records) == ["11", "12", "13"]


def _install_step_run(tmp_path, version):
    """Run the install step with a stand-in `python` that records `pip`."""
    action = (ROOT / "action.yml").read_text()
    step = _action_step(action, "Install LLM Preflight")
    pinned = dict(
        re.findall(r'^        (PINNED_\w+): "([^"]*)"(?:  #.*)?$', step, re.MULTILINE)
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    command = bin_dir / "python"
    command.write_text(
        '#!/bin/bash\necho "$*" > "$CALL"\n'
        '[ "$4" != "--require-hashes" ] || cat "$6" > "$REQUIREMENTS"\n'
    )
    command.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", _action_script(action, "Install LLM Preflight")],
        env={
            **pinned,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "PACKAGE_VERSION": version,
            "CALL": str(tmp_path / "call"),
            "REQUIREMENTS": str(tmp_path / "requirements"),
        },
        capture_output=True,
        text=True,
        timeout=HANG_GUARD_SECONDS,
        check=True,
    )
    return pinned, (tmp_path / "call").read_text().strip(), result.stdout


def test_default_version_installs_by_hash(tmp_path):
    version = _published_version()

    pinned, call, output = _install_step_run(tmp_path, version)

    assert pinned["PINNED_VERSION"] == version
    assert re.fullmatch("[0-9a-f]{64}", pinned["PINNED_SHA256"])
    assert call.startswith("-m pip install --require-hashes --requirement ")
    assert (tmp_path / "requirements").read_text() == (
        f"llm-preflight=={version} --hash=sha256:{pinned['PINNED_SHA256']}\n"
    )
    assert "hash was not checked" not in output


def test_another_version_says_its_hash_was_not_checked(tmp_path):
    _, call, output = _install_step_run(tmp_path, "2.33.0")

    assert call == "-m pip install llm-preflight==2.33.0"
    assert "hash was not checked" in output


def test_general_bug_form_requests_a_safe_reproduction():
    form = (ROOT / ".github/ISSUE_TEMPLATE/bug.yml").read_text()
    for field in ("version", "reproduction", "expected", "actual"):
        assert f"id: {field}" in form
    assert "Do not include API keys" in form
    assert "private prompts" in form
    assert "security/advisories/new" in form


def test_installed_cli_smoke_covers_both_supported_systems():
    workflow = (ROOT / ".github/workflows/tests.yml").read_text()
    smoke = workflow.split("  install-smoke:", 1)[-1]
    assert "os: [ubuntu-latest, macos-latest]" in smoke
    assert "runs-on: ${{ matrix.os }}" in smoke
    assert "llm-preflight --audit-source" in smoke
    assert "--contract-check" in smoke
    assert "llm-preflight-mcp --workspace" in smoke


def test_v3_source_and_upgrade_guidance_agree():
    assert int(__version__.split(".")[0]) >= 3
    readme = (ROOT / "README.md").read_text()
    assert "#removed-in-300" in readme
    assert "--profiles" in readme and "--tests" in readme
    assert "approval receipts" in readme
    assert "## Supported versions" in (ROOT / "SECURITY.md").read_text()


def test_agent_guidance_reports_saved_evidence_and_price_sources():
    from llm_preflight.mcp import SAFE_WORKFLOW

    for guidance in (
        SAFE_WORKFLOW,
        (ROOT / "plugins/llm-preflight/skills/llm-preflight/SKILL.md").read_text(),
        (ROOT / "docs/automation/coding-agents.md").read_text(),
        (ROOT / "docs/automation/mcp.md").read_text(),
    ):
        assert "report the saved `result_path`" in " ".join(guidance.lower().split())
        assert "`price_source`" in guidance
