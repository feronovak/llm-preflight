"""The Claude Code plugin's Stop hook: no spend, no approval, never a false pass."""

import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from llm_preflight import __version__, mcp_schema

ROOT = Path(__file__).parent.parent
PLUGIN = ROOT / "plugins/llm-preflight"
SCRIPT = PLUGIN / "hooks/preflight_stop.py"

CONFIG = {
    "name": "support",
    "prompt": "Reply with ok",
    "models": [{"provider": "mock", "model": "mock-small", "response": "ok"}],
}
VALIDATION = {"exact": "ok"}
_REJECTED = {"name": "wrong-reply", "response": "other", "expect": "fail"}
PASSING = [{"name": "good-reply", "response": "ok", "expect": "pass"}, _REJECTED]
FAILING = [{"name": "bad-reply", "response": "no", "expect": "pass"}, _REJECTED]
MODEL_ID_SOURCE = 'MODEL = "gpt-4.1"\n'

_SHIM = """#!{python}
import json, os, runpy, sys

with open(os.environ["SHIM_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
fake = os.environ.get("SHIM_FAKE")
if fake:
    exec(fake)
else:
    sys.path.insert(0, {root!r})
    runpy.run_module("llm_preflight", run_name="__main__", alter_sys=True)
"""

_NO_SOCKETS = """import os, socket

def _refuse(*args, **kwargs):
    with open(os.environ["SOCKET_LOG"], "a") as log:
        log.write("socket\\n")
    raise OSError("network is blocked in this test")

socket.socket.connect = _refuse
socket.socket.connect_ex = _refuse
socket.create_connection = _refuse
socket.getaddrinfo = _refuse
"""


class Project:
    """A temporary Git repository, a recording CLI shim and the hook runner."""

    def __init__(self, base: Path, directory: str = "project") -> None:
        self.root = base / directory
        self.data = base / "data"
        self.log = base / "argv.log"
        self.socket_log = base / "socket.log"
        self.bin = base / "bin"
        self.site = base / "site"
        for path in (self.root, self.data, self.bin, self.site):
            path.mkdir(parents=True)
        shim = self.bin / "llm-preflight"
        shim.write_text(
            _SHIM.format(python=sys.executable, root=str(ROOT)), encoding="utf-8"
        )
        shim.chmod(0o755)
        (self.site / "sitecustomize.py").write_text(_NO_SOCKETS, encoding="utf-8")
        self.git("init", "-q")

    def git(self, *arguments: str) -> None:
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                *arguments,
            ],
            cwd=self.root,
            check=True,
            capture_output=True,
        )

    def write(self, relative: str, text: str) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, config: dict | None = None, name: str = "benchmark.json") -> None:
        self.write(name, json.dumps(CONFIG if config is None else config))
        self.git("add", "-A")
        self.git("commit", "-qm", "base")

    def env(self, **extra: str) -> dict[str, str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("CLAUDE_", "SHIM_"))
        }
        env.update(
            PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            PYTHONPATH=str(self.site),
            CLAUDE_PROJECT_DIR=str(self.root),
            CLAUDE_PLUGIN_DATA=str(self.data),
            SHIM_LOG=str(self.log),
            SOCKET_LOG=str(self.socket_log),
        )
        env.update(extra)
        return env

    def run(
        self,
        payload: dict | str | None = None,
        env: dict[str, str] | None = None,
    ) -> dict | None:
        """Run the hook; return its decoded output, or None when it was silent."""
        if payload is None:
            payload = {"session_id": "s1", "stop_hook_active": False}
        if isinstance(payload, dict):
            payload = json.dumps({"cwd": str(self.root), **payload})
        completed = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=payload,
            env=env or self.env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stderr == ""
        return json.loads(completed.stdout) if completed.stdout.strip() else None

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture
def project(tmp_path):
    return Project(tmp_path)


def _fixtures(fixtures: list[dict]) -> dict:
    return {**CONFIG, "validation": VALIDATION, "validation_fixtures": fixtures}


# --- Runs both checks ------------------------------------------------------------


def test_stop_hook_warns_when_a_change_touches_a_model_id(project):
    project.commit()
    project.write("app.py", MODEL_ID_SOURCE)

    output = project.run()

    assert set(output) == {"systemMessage"}
    assert "model ID gpt-4.1 in app.py" in output["systemMessage"]
    assert "--dry-run --json" in output["systemMessage"]


def test_stop_hook_does_not_print_a_secret_keyed_value(project):
    project.commit()
    project.write(
        "c.yaml",
        "DB_PASS_MODEL: hunter2-Zx9q\nMODEL_PASSWORD: o1-Zx9qLw7\n"  # pragma: allowlist secret
        "MODEL_COOKIE: hunter2-a1\nMODEL_PSW: hunter2-b2\nDBPASS_MODEL: hunter2-c3\n"  # pragma: allowlist secret
        "secrets:\n  model: hunter2-d4\n",  # pragma: allowlist secret
    )

    output = json.dumps(project.run())

    assert "hunter2" not in output
    assert "Zx9qLw7" not in output


def test_stop_hook_places_an_unknown_model_id_without_its_name(project):
    project.commit()
    project.write("c.yaml", "model: zzmark-1\n")

    output = project.run()

    assert "an unknown model ID at c.yaml:1" in output["systemMessage"]
    assert "zzmark" not in json.dumps(output)


def test_stop_hook_reports_a_second_unknown_model_on_one_line(project):
    project.commit()
    project.write("sub/c.yaml", "model: zzmark-1\n")
    env = project.env(CLAUDE_PROJECT_DIR=str(project.root / "sub"))
    project.write("sub/benchmark.json", json.dumps(CONFIG))
    assert project.run(env=env) is not None
    assert project.run(env=env) is None

    project.write("sub/c.yaml", "model: zzmark-2\n")
    output = project.run(env=env)

    assert "an unknown model ID at sub/c.yaml:1" in output["systemMessage"]
    assert "zzmark" not in json.dumps(output)
    state = (project.data / "stop-hook-state.json").read_text()
    assert "zzmark" not in state


@pytest.mark.parametrize("field", ["prompt", "json_schema", "tools"])
def test_stop_hook_warns_when_a_change_touches_a_prompt_schema_or_tool(project, field):
    project.commit()
    project.write("app.py", f'REQUEST = {{"{field}": "x"}}\n')

    output = project.run()

    assert set(output) == {"systemMessage"}
    assert f"{field} in app.py" in output["systemMessage"]


def test_stop_hook_runs_contract_check_when_fixtures_are_declared(project):
    project.commit(_fixtures(PASSING))
    project.write("app.py", MODEL_ID_SOURCE)

    output = project.run()

    assert set(output) == {"systemMessage"}
    assert [call[1] for call in project.calls()] == [
        "--change-plan=HEAD",
        "--contract-check",
    ]


def test_stop_hook_reads_the_config_option(project):
    project.commit(name="llm/check.json")
    project.write("app.py", MODEL_ID_SOURCE)

    output = project.run(env=project.env(CLAUDE_PLUGIN_OPTION_CONFIG="llm/check.json"))

    assert "model ID gpt-4.1 in app.py" in output["systemMessage"]
    assert project.calls()[0][0] == "llm/check.json"


def test_stop_hook_never_reads_a_config_option_as_a_flag(project):
    project.commit(name="--run")
    project.write("app.py", MODEL_ID_SOURCE)

    project.run(env=project.env(CLAUDE_PLUGIN_OPTION_CONFIG="--run"))

    assert project.calls()[0][0] == os.path.join(".", "--run")


def test_stop_hook_uses_the_input_cwd_without_a_project_dir(project):
    project.commit()
    project.write("app.py", MODEL_ID_SOURCE)
    env = project.env()
    del env["CLAUDE_PROJECT_DIR"]

    output = project.run(env=env)

    assert "model ID gpt-4.1 in app.py" in output["systemMessage"]


# --- No paid request, no inferred approval --------------------------------------


def test_stop_hook_invokes_only_change_plan_and_contract_check_without_env_files(
    project,
):
    project.commit(_fixtures(PASSING))
    project.write("app.py", MODEL_ID_SOURCE)

    project.run()

    assert project.calls() == [
        ["benchmark.json", "--change-plan=HEAD", "--json", "--no-env-file"],
        ["benchmark.json", "--contract-check", "--json", "--no-env-file"],
    ]


def test_stop_hook_makes_no_network_request(project):
    project.commit(_fixtures(PASSING))
    project.write("app.py", MODEL_ID_SOURCE)

    output = project.run()

    assert "model ID" in output["systemMessage"]
    assert len(project.calls()) == 2
    assert not project.socket_log.exists()


@pytest.mark.parametrize("fixtures", [PASSING, FAILING])
def test_stop_hook_wording_grants_no_approval(project, fixtures):
    project.commit(_fixtures(fixtures))
    project.write("app.py", MODEL_ID_SOURCE)

    output = project.run()

    text = " ".join(output.values()).casefold()
    assert "no paid request was made" in text
    assert "explicit instruction" in text
    assert "confirm_paid_run" not in text
    assert "approv" not in text


# --- Block rule -------------------------------------------------------------------


def test_stop_hook_blocks_once_on_a_failing_contract_fixture(project):
    project.commit(_fixtures(FAILING))
    project.write("app.py", MODEL_ID_SOURCE)

    output = project.run()

    assert output["decision"] == "block"
    assert "bad-reply expected pass, got fail" in output["reason"]
    assert "do not weaken validators or fixtures" in output["reason"]
    assert "Start no paid run" in output["reason"]


def test_stop_hook_names_a_failing_prompt_fixture(project):
    config = {
        **CONFIG,
        "prompts": [
            {
                "name": "refund",
                "prompt": "Reply with ok",
                "validation": VALIDATION,
                "validation_fixtures": FAILING,
            }
        ],
    }
    del config["prompt"]
    project.commit(config)
    project.write("app.py", MODEL_ID_SOURCE)

    output = project.run()

    assert "prompt refund fixture bad-reply" in output["reason"]


def test_stop_hook_does_not_block_when_stop_hook_active(project):
    project.commit(_fixtures(FAILING))
    project.write("app.py", MODEL_ID_SOURCE)

    output = project.run({"session_id": "s1", "stop_hook_active": True})

    assert set(output) == {"systemMessage"}
    assert "bad-reply expected pass, got fail" in output["systemMessage"]


def test_stop_hook_does_not_block_twice_for_the_same_result(project):
    project.commit(_fixtures(FAILING))
    project.write("app.py", MODEL_ID_SOURCE)

    assert project.run()["decision"] == "block"
    assert project.run() is None


# --- Edge cases -------------------------------------------------------------------


def test_stop_hook_is_silent_when_no_llm_surface_changed(project):
    project.commit(_fixtures(FAILING))
    project.write("notes.py", "COUNT = 1\n")

    assert project.run() is None
    assert len(project.calls()) == 1


def test_stop_hook_is_silent_without_a_benchmark_config(project):
    project.write("app.py", MODEL_ID_SOURCE)

    assert project.run() is None
    assert project.calls() == []


@pytest.mark.parametrize("payload", ["", "not json", "[1]", "{}"])
def test_stop_hook_survives_malformed_input(project, payload):
    project.commit()
    env = project.env()
    del env["CLAUDE_PROJECT_DIR"]

    assert project.run(payload, env=env) is None


@pytest.mark.parametrize(
    ("fake", "reason"),
    [
        ("sys.exit(2)", "exited 2"),
        ("print('not json')", "no JSON report"),
        ("print('[]')", "no JSON report"),
        ("sys.exit(1)", "exited 1"),
    ],
)
def test_stop_hook_reports_inconclusive_without_blocking(project, fake, reason):
    project.commit()
    project.write("app.py", MODEL_ID_SOURCE)

    output = project.run(env=project.env(SHIM_FAKE=fake))

    assert set(output) == {"systemMessage"}
    assert "llm-preflight hook: inconclusive:" in output["systemMessage"]
    assert reason in output["systemMessage"]


def test_stop_hook_reports_a_missing_cli_as_inconclusive(project, tmp_path):
    project.commit()
    empty = tmp_path / "empty"
    empty.mkdir()

    output = project.run(env=project.env(PATH=str(empty)))

    assert set(output) == {"systemMessage"}
    assert "inconclusive: llm-preflight is not on PATH" in output["systemMessage"]


def test_stop_hook_reports_a_timeout_as_inconclusive(project, monkeypatch, capsys):
    project.commit()
    project.write("app.py", MODEL_ID_SOURCE)
    spec = importlib.util.spec_from_file_location("preflight_stop", SCRIPT)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.setattr(hook, "TIMEOUT_SECONDS", 0.2)
    for name, value in project.env(SHIM_FAKE="import time; time.sleep(5)").items():
        monkeypatch.setenv(name, value)
    stdin = io.TextIOWrapper(io.BytesIO(b'{"session_id": "s1"}'))
    monkeypatch.setattr(sys, "stdin", stdin)

    hook.main()

    output = json.loads(capsys.readouterr().out)
    assert set(output) == {"systemMessage"}
    assert "inconclusive:" in output["systemMessage"]
    assert "timed out" in output["systemMessage"]


def test_stop_hook_reports_a_directory_outside_git_as_inconclusive(tmp_path):
    project = Project(tmp_path)
    (project.root / ".git").rename(tmp_path / "not-git")
    project.write("benchmark.json", json.dumps(CONFIG))

    output = project.run(env=project.env(GIT_CEILING_DIRECTORIES=str(tmp_path)))

    assert set(output) == {"systemMessage"}
    assert "inconclusive:" in output["systemMessage"]


def test_stop_hook_reports_unreadable_files_as_incomplete(project):
    project.commit()
    (project.root / "prompt.py").write_bytes(b'prompt = "\xff"\n')

    output = project.run()

    assert set(output) == {"systemMessage"}
    assert "inconclusive:" in output["systemMessage"]
    assert "prompt.py" in output["systemMessage"]


def test_stop_hook_reports_a_result_once_per_session(project):
    project.commit()
    project.write("app.py", MODEL_ID_SOURCE)

    assert project.run() is not None
    assert project.run() is None
    assert project.run({"session_id": "s2"}) is not None

    state = project.data / "stop-hook-state.json"
    assert state.stat().st_mode & 0o777 == 0o600


def test_stop_hook_keeps_the_last_hundred_sessions(project):
    project.commit()
    project.write("app.py", MODEL_ID_SOURCE)
    state = project.data / "stop-hook-state.json"
    state.write_text(
        json.dumps({"sessions": {f"old-{index}": [] for index in range(100)}})
    )

    project.run()

    sessions = json.loads(state.read_text())["sessions"]
    assert len(sessions) == 100
    assert "old-0" not in sessions
    assert "s1" in sessions


@pytest.mark.parametrize("content", ["not json", "[]", '{"sessions": {"s1": 5}}'])
def test_stop_hook_ignores_a_damaged_state_file(project, content):
    project.commit()
    project.write("app.py", MODEL_ID_SOURCE)
    (project.data / "stop-hook-state.json").write_text(content)

    assert project.run() is not None
    assert project.run() is None


def test_stop_hook_reports_every_turn_without_plugin_data(project):
    project.commit()
    project.write("app.py", MODEL_ID_SOURCE)
    env = project.env()
    del env["CLAUDE_PLUGIN_DATA"]

    assert project.run(env=env) is not None
    assert project.run(env=env) is not None


def test_stop_hook_handles_a_unicode_path(tmp_path):
    project = Project(tmp_path, "projekt-žltý")
    project.commit()
    project.write("služby/ünïcode.py", MODEL_ID_SOURCE)

    output = project.run()

    assert "služby/ünïcode.py" in output["systemMessage"]


# --- Manifests --------------------------------------------------------------------


def test_claude_plugin_manifests_point_at_the_shared_plugin():
    marketplace = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text())
    plugin = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text())
    hooks = json.loads((PLUGIN / plugin["hooks"]).read_text())

    assert marketplace["name"] == "llm-preflight"
    assert marketplace["owner"]["name"] == "feronovak"
    assert [(item["name"], item["source"]) for item in marketplace["plugins"]] == [
        ("llm-preflight", "./plugins/llm-preflight")
    ]
    assert plugin["name"] == "llm-preflight"
    assert plugin["version"] == __version__
    assert plugin["userConfig"]["config"]["default"] == "benchmark.json"
    assert (PLUGIN / "skills/llm-preflight/SKILL.md").is_file()
    assert list(hooks["hooks"]) == ["Stop"]
    (entry,) = hooks["hooks"]["Stop"]
    assert entry["hooks"] == [
        {
            "type": "command",
            "command": 'python3 "${CLAUDE_PLUGIN_ROOT}/hooks/preflight_stop.py"',
            "timeout": 60,
        }
    ]


def test_codex_discovers_no_hook_in_the_shared_plugin():
    # Codex loads hooks/hooks.json by default; this hook is for Claude Code only.
    assert not (PLUGIN / "hooks/hooks.json").exists()
    codex = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_text())
    assert "hooks" not in codex


def test_the_skill_names_every_mcp_tool():
    skill = (PLUGIN / "skills/llm-preflight/SKILL.md").read_text()

    missing = [t["name"] for t in mcp_schema.tools() if f"`{t['name']}`" not in skill]

    assert missing == []


def test_the_skill_does_not_say_draft_contract_reads_a_config():
    skill = " ".join((PLUGIN / "skills/llm-preflight/SKILL.md").read_text().split())

    assert "the other MCP tools read an existing config" not in skill
    assert "`draft_contract` needs no config" in skill


def test_the_skill_passes_to_only_when_the_server_lists_it():
    skill = " ".join((PLUGIN / "skills/llm-preflight/SKILL.md").read_text().split())

    assert "`audit_source` input schema lists `to` (3.0.0 and later)" in skill
    assert "otherwise leave `to` out" in skill


def test_the_skill_gives_the_current_audit_verdict_and_ok():
    skill = " ".join((PLUGIN / "skills/llm-preflight/SKILL.md").read_text().split())
    audit = skill.split("1. Use `validate_config`")[0]

    assert "or more references have no snapshot row than have a verdict" in audit
    assert "From 3.0.0 `ok` is `true` only when `decision` is `pass`" in audit
    assert "an older server always returns `true`" in audit
    assert "`ok` does not reflect it" not in audit


@pytest.mark.parametrize(
    "source,signal",
    [
        ('model = f"gpt-{tier}"\n', "a model built at run time at app.py:1"),
        ('model = "the large one"\n', "a model value the scan skipped at app.py:1"),
    ],
)
def test_stop_hook_places_an_unverified_model(project, source, signal):
    project.commit()
    project.write("app.py", source)

    output = project.run()

    assert signal in output["systemMessage"]
