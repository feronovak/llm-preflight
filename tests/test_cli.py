import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from llm_preflight import cli, reporting, retirements, runner
from llm_preflight import plan as planning
from llm_preflight.commands import common
from llm_preflight.commands import init as init_command
from llm_preflight.commands import run as run_command
from llm_preflight.config import load_config
from llm_preflight.contracts import value_fingerprint
from llm_preflight.decision import build_decision


def test_audit_source_is_a_no_config_no_spend_json_command(
    monkeypatch, tmp_path, capsys
):
    source = tmp_path / "app.py"
    source.write_text('model = "gpt-5.4-mini"\n')
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "--audit-source", str(tmp_path), "--json"],
    )

    cli.main()
    output = json.loads(capsys.readouterr().out)
    assert output["network_accessed"] is False
    assert output["references"][0]["path"] == "app.py"


def test_contract_check_runs_validation_fixtures_and_tool_lint_without_a_benchmark(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"Return JSON","validation":{"json_object":true},'
        '"validation_fixtures":[{"name":"object","response":"{}","expect":"pass"},'
        '{"name":"array","response":"[]","expect":"fail"}],'
        '"tools":[{"name":"lookup","description":"Look up a record.",'
        '"parameters":{"type":"object","properties":{}}}],'
        '"models":[{"provider":"mock","model":"local","response":"{}"}]}'
    )
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark",
        lambda *_args, **_kwargs: pytest.fail("contract check must not benchmark"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--contract-check", "--json"],
    )

    cli.main()

    assert json.loads(capsys.readouterr().out) == {
        "ok": True,
        "fixtures": [
            {"name": "object", "expected": "pass", "actual": "pass"},
            {"name": "array", "expected": "fail", "actual": "fail"},
        ],
        "prompt_fixtures": [],
        "unproven_prompts": [],
        "tools": [{"name": "lookup", "ok": True}],
    }


def test_contract_check_does_not_load_an_environment_file(monkeypatch, tmp_path):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"Reply with ok","validation":{"exact":"ok"},'
        '"validation_fixtures":[{"name":"ok","response":"ok","expect":"pass"},'
        '{"name":"wrong","response":"no","expect":"fail"}],'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )
    monkeypatch.setattr(
        common,
        "load_config_env_file",
        lambda *_args: pytest.fail("contract check must not load an environment file"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--contract-check"],
    )

    cli.main()


def test_change_plan_is_git_aware_and_does_not_load_credentials(
    monkeypatch, tmp_path, capsys
):
    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, text=True, capture_output=True
        )

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test User")
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"Reply with ok","validation":{"exact":"ok"},'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )
    app = tmp_path / "app.py"
    app.write_text('model = "gpt-5.4-mini"\n')
    git("add", "benchmark.json", "app.py")
    git("commit", "-m", "initial")
    app.write_text('model = "gpt-5.5"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        common,
        "load_config_env_file",
        lambda *_args: pytest.fail("change plan must not load an environment file"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--change-plan", "HEAD", "--json"],
    )

    cli.main()

    output = json.loads(capsys.readouterr().out)
    assert output["change_plan"]["changed_files"] == ["app.py"]
    assert output["change_plan"]["paid_work_authorized"] is False
    assert output["recommended_commands"][-1].endswith("--dry-run --json")


def test_config_env_file_reference_is_loaded_when_no_cli_override(
    monkeypatch, tmp_path
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"env_file":"credentials/team.env","prompt":"ok",'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )
    loaded = []
    monkeypatch.setattr("llm_preflight.env.load_env_file", loaded.append)

    common.load_config_env_file(
        config, type("Args", (), {"no_env_file": False, "env_file": None})()
    )

    assert loaded == [tmp_path / "credentials/team.env"]


def test_doctor_reports_redacted_credential_provenance_from_config_env_file(
    monkeypatch, tmp_path, capsys
):
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    (credentials / "team.env").write_text("TEST_OPENAI_KEY=not-for-output\n")
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"env_file":"credentials/team.env","prompt":"ok",'
        '"models":[{"provider":"openai","model":"gpt-test",'
        '"api_key_env":"TEST_OPENAI_KEY"}]}'
    )
    monkeypatch.delenv("TEST_OPENAI_KEY", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--doctor", "--json"]
    )

    cli.main()

    report = json.loads(capsys.readouterr().out)
    assert report["environment"] == {
        "source": "config",
        "path": str(credentials / "team.env"),
        "status": "present",
    }
    assert report["checks"][0]["credential_source"] == "env_file"
    assert "not-for-output" not in json.dumps(report)


def _staging_overlay_config(tmp_path, monkeypatch):
    """A base and a `staging` env file naming the same key with different values."""
    for name in ("base", "staging"):
        (tmp_path / f"{name}.env").write_text(
            f"TEST_OVERLAY_KEY={name}-key\nTEST_{name.upper()}_ONLY=1\n"
        )
    for key in ("TEST_OVERLAY_KEY", "TEST_BASE_ONLY", "TEST_STAGING_ONLY"):
        monkeypatch.setenv(key, "unset")
        monkeypatch.delenv(key)
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"env_file":"base.env","prompt":"ok","repetitions":1,"warmups":0,'
        '"environments":{"staging":{"env_file":"staging.env"}},'
        '"models":[{"provider":"openai","model":"gpt-test",'
        '"api_key_env":"TEST_OVERLAY_KEY"}]}'  # pragma: allowlist secret
    )
    return config


def test_doctor_with_env_loads_the_overlay_env_file(monkeypatch, tmp_path, capsys):
    config = _staging_overlay_config(tmp_path, monkeypatch)
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--env", "staging", "--doctor", "--json"],
    )

    cli.main()

    report = json.loads(capsys.readouterr().out)
    assert report["environment"]["path"] == str(tmp_path / "staging.env")
    assert report["checks"][0]["credential_source"] == "env_file"
    assert os.environ["TEST_OVERLAY_KEY"] == "staging-key"
    assert "TEST_BASE_ONLY" not in os.environ


def test_run_with_env_sends_the_overlay_credentials(monkeypatch, tmp_path):
    sent = _capture_requests(monkeypatch, tmp_path)
    config = _staging_overlay_config(tmp_path, monkeypatch)
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--env", "staging", "--no-save"],
    )

    with contextlib.suppress(SystemExit):
        cli.main()

    assert {authorization for _url, authorization in sent} == {"Bearer staging-key"}
    assert "TEST_BASE_ONLY" not in os.environ


def test_doctor_reports_an_explicitly_selected_missing_env_file(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"env_file":"credentials/missing.env","prompt":"ok",'
        '"models":[{"provider":"openai","model":"gpt-test",'
        '"api_key_env":"MISSING_OPENAI_KEY"}]}'
    )
    monkeypatch.delenv("MISSING_OPENAI_KEY", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--doctor", "--json"]
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["environment"]["status"] == "missing_file"
    assert report["environment"]["path"] == str(tmp_path / "credentials/missing.env")


def test_dry_run_writes_and_verifies_a_non_authorizing_approval_receipt(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    receipt = tmp_path / "approval.json"
    config.write_text(
        '{"prompt":"Reply with ok","validation":{"exact":"ok"},'
        '"models":[{"provider":"mock","model":"local","response":"ok",'
        '"input_cost_per_million":1,"output_cost_per_million":1}],'
        '"max_requests":12,"max_estimated_cost_usd":0.01}'
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(config),
            "--dry-run",
            "--no-env-file",
            "--approval-receipt",
            str(receipt),
            "--approval-note",
            "Reviewed by the release owner.",
            "--approval-expires-at",
            "2099-01-01T00:00:00+00:00",
            "--json",
        ],
    )

    cli.main()

    written = json.loads(receipt.read_text())
    assert written["authorizes_paid_run"] is False
    assert json.loads(capsys.readouterr().out)["approval_receipt"]["receipt"] == written

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(config),
            "--dry-run",
            "--no-env-file",
            "--verify-approval-receipt",
            str(receipt),
            "--json",
        ],
    )
    cli.main()

    assert json.loads(capsys.readouterr().out)["approval_verification"] == {
        "ok": True,
        "state": "recorded",
        "reason": "receipt matches the current no-spend plan and has not expired",
        "authorizes_paid_run": False,
    }


def test_main_selects_named_custom_prompt_non_interactively(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompts":[{"name":"csv-review","prompt":"Review this CSV"}],'
        '"models":[{"model":"fake","base_url":"https://api.example.com/v1"}]}'
    )
    captured_config = {}
    result = {"models": [{"summary": {"failed": 0}}], "decision": {"state": "pass"}}

    def fake_run(value, **kwargs):
        captured_config.update(value)
        return result

    monkeypatch.setattr("llm_preflight.runner.run_benchmark", fake_run)
    monkeypatch.setattr(
        "llm_preflight.runner.save_result", lambda *args: tmp_path / "result.json"
    )
    monkeypatch.setattr(
        "llm_preflight.reporting.console_report", lambda *args, **kwargs: "rendered"
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--prompt", "csv-review"]
    )

    cli.main()

    assert captured_config["prompt_name"] == "csv-review"
    assert captured_config["prompt"] == "Review this CSV"
    assert capsys.readouterr().out.strip() == "rendered"


def test_main_allows_tests_alias_for_profiles(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompts":[{"name":"csv-review","prompt":"Review this CSV"}],'
        '"models":[{"model":"fake","base_url":"https://api.example.com/v1"}]}'
    )
    captured = {}
    result = {"models": [{"summary": {"failed": 0}}], "decision": {"state": "pass"}}

    def fake_run(value, **kwargs):
        captured.update(value=value, kwargs=kwargs)
        return result

    monkeypatch.setattr("llm_preflight.runner.run_benchmark", fake_run)
    monkeypatch.setattr(
        "llm_preflight.runner.save_result", lambda *args: tmp_path / "result.json"
    )
    monkeypatch.setattr(
        "llm_preflight.reporting.console_report", lambda *args, **kwargs: "rendered"
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--tests", "classification,csv-review"],
    )

    cli.main()

    assert captured["kwargs"]["profile_selector"] == "classification,csv-review"
    assert capsys.readouterr().out.strip() == "rendered"


def test_version_flag_prints_package_version(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--version"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 0
    from llm_preflight import __version__

    assert capsys.readouterr().out.strip() == f"llm-preflight {__version__}"


def test_help_describes_smoke_as_a_reduced_run(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--help"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 0
    output = " ".join(capsys.readouterr().out.split())
    assert "reduced live benchmark" in output
    assert "no warmups" in output


def test_help_explains_safe_agent_smoke_preflight(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--help"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 0
    output = " ".join(capsys.readouterr().out.split())
    assert "cross-provider preflight" in output
    assert "agent-smoke is the recommended" in output
    assert "safe preview" in output


def test_migration_check_dry_run_uses_fast_response_contract(
    monkeypatch, tmp_path, capsys
):
    config_path = tmp_path / "benchmark.json"
    config_path.write_text(
        json.dumps(
            {
                "name": "candidate-review",
                "prompt": "ignored by the migration check",
                "models": [{"provider": "mock", "model": "local", "response": "ok"}],
                "suite_repetitions": 4,
                "warmups": 2,
            }
        )
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config_path), "--migration-check", "--dry-run", "--json"],
    )

    cli.main()

    plan = json.loads(capsys.readouterr().out)
    assert plan["benchmark"] == "candidate-review-migration-check"
    assert plan["tests"] == ["quick-migration-check"]
    assert plan["requests"] == 3


def test_migration_check_requires_a_benchmark_configuration(monkeypatch, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "--quick",
            "Reply with ok.",
            "--models",
            "mock:local",
            "--migration-check",
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert (
        "--migration-check requires a benchmark configuration"
        in capsys.readouterr().err
    )


def test_main_init_creates_a_no_key_mock_benchmark(monkeypatch, tmp_path, capsys):
    config_path = tmp_path / "first-benchmark.json"
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "init", str(config_path)])

    cli.main()

    config = json.loads(config_path.read_text())
    assert config["name"] == "first-run"
    assert config["models"] == [
        {
            "name": "local-mock",
            "provider": "mock",
            "model": "local",
            "response": "ok",
            "input_cost_per_million": 0,
            "output_cost_per_million": 0,
        }
    ]
    assert config["validation"] == {"exact": "ok"}
    assert config["warmups"] == 0
    output = capsys.readouterr().out
    assert "Created" in output


def test_main_init_prints_module_commands_when_run_with_python_module(
    monkeypatch, tmp_path, capsys
):
    config_path = tmp_path / "first-benchmark.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [str(Path(cli.__file__)), "init", str(config_path)],
    )

    cli.main()

    output = capsys.readouterr().out
    assert (
        f"Run the no-key demo: python3 -m llm_preflight {config_path} --no-save"
        in output
    )


def test_main_init_refuses_to_overwrite_a_config(monkeypatch, tmp_path, capsys):
    config_path = tmp_path / "benchmark.json"
    config_path.write_text('{"prompt":"keep this"}\n')
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "init", str(config_path)])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert config_path.read_text() == '{"prompt":"keep this"}\n'
    assert "already exists" in capsys.readouterr().err


def test_init_manages_an_opt_in_agent_instruction_block(monkeypatch, tmp_path):
    config_path = tmp_path / "benchmark.json"
    instructions = tmp_path / "AGENTS.md"
    instructions.write_text("# Project instructions\n\nKeep this user text.\n")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "init",
            str(config_path),
            "--agent-instructions",
            str(instructions),
        ],
    )

    cli.main()

    first = instructions.read_text()
    assert first.startswith("# Project instructions\n\nKeep this user text.\n")
    assert init_command.INSTRUCTION_BLOCK_START in first
    assert init_command.INSTRUCTION_BLOCK_END in first
    assert "Treat a validator failure as evidence" in first
    assert "use `provider:model`" in first
    assert "Surface every `blocking_warnings` entry verbatim" in first
    assert (
        init_command._INSTRUCTION_BLOCK
        in Path("docs/automation/coding-agents.md").read_text()
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "init",
            str(config_path),
            "--force",
            "--agent-instructions",
            str(instructions),
        ],
    )
    cli.main()
    assert instructions.read_bytes() == first.encode()


def test_init_instruction_check_detects_drift_without_mutating_files(
    monkeypatch, tmp_path, capsys
):
    config_path = tmp_path / "benchmark.json"
    instructions = tmp_path / "AGENTS.md"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "init",
            str(config_path),
            "--agent-instructions",
            str(instructions),
        ],
    )
    cli.main()
    config_before = config_path.read_bytes()
    instructions.write_text(
        instructions.read_text().replace("Run `--doctor`", "Do not run `--doctor`")
    )
    drifted = instructions.read_bytes()

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "init",
            "--agent-instructions",
            str(instructions),
            "--check",
        ],
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 1
    assert instructions.read_bytes() == drifted
    assert config_path.read_bytes() == config_before
    assert "drifted" in capsys.readouterr().err


def test_instruction_check_names_a_safe_refresh(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    config.write_text("{}")
    instructions = tmp_path / "my AGENTS.md"
    instructions.write_text(
        f"{init_command.INSTRUCTION_BLOCK_START}\nsaved by 2.34.1\n"
        f"{init_command.INSTRUCTION_BLOCK_END}\n"
    )
    check = ["llm-preflight", "init", "--agent-instructions", str(instructions)]
    monkeypatch.setattr(sys, "argv", [*check, "--check"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 1
    command = capsys.readouterr().err.split("`")[1]
    arguments = shlex.split(command)
    refresh = arguments[arguments.index("init") :]
    assert "--refresh" in refresh
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *refresh])
    cli.main()
    assert config.read_text() == "{}"
    assert "`models_data`" in instructions.read_text()
    assert "`bundled_status`" in instructions.read_text()
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "benchmark.json",
        "my AGENTS.md",
    ]
    monkeypatch.setattr(sys, "argv", [*check, "--check"])
    cli.main()
    assert "is current" in capsys.readouterr().out


def test_instruction_check_names_no_refresh_for_a_json_target(
    monkeypatch, tmp_path, capsys
):
    target = tmp_path / "notes.json"
    argv = ["llm-preflight", "init", "--agent-instructions", str(target), "--check"]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 1
    message = capsys.readouterr().err
    assert "--refresh does not write to a .json file" in message
    assert "`" not in message
    assert not target.exists()


@pytest.mark.parametrize(
    ("before", "head", "tail"),
    [
        (None, "", "\n"),
        ("# Notes \u00e9\n", "# Notes \u00e9\n", "\n"),
        (
            (
                "top\n<!-- llm-preflight:agent-instructions:v1:start -->\nold\n"
                "<!-- llm-preflight:agent-instructions:v1:end -->\nbottom\n"
            ),
            "top\n",
            "\nbottom\n",
        ),
    ],
)
def test_init_refresh_writes_only_the_managed_block(
    monkeypatch, tmp_path, before, head, tail
):
    monkeypatch.chdir(tmp_path)
    instructions = tmp_path / "AGENTS.md"
    if before is not None:
        instructions.write_text(before, encoding="utf-8")
    argv = ["llm-preflight", "init", "--agent-instructions", "AGENTS.md", "--refresh"]
    monkeypatch.setattr(sys, "argv", argv)

    cli.main()

    expected = f"{head}{init_command._INSTRUCTION_BLOCK}{tail}"
    assert instructions.read_text(encoding="utf-8") == expected
    assert [path.name for path in tmp_path.iterdir()] == ["AGENTS.md"]


@pytest.mark.parametrize(
    "extra",
    [
        ["--check"],
        ["--force"],
        ["benchmark.json"],
        ["other.json"],
        ["--template", "mock"],
        ["--template", "provider"],
        ["--provider", "openai"],
        ["--model", "m"],
        ["--api-key-env", "NAME"],
        ["--env-file", "vars.txt"],
        ["--write-env-example"],
    ],
)
def test_init_refresh_refuses_config_options(monkeypatch, tmp_path, capsys, extra):
    monkeypatch.chdir(tmp_path)
    argv = ["llm-preflight", "init", "--agent-instructions", "AGENTS.md", "--refresh"]
    monkeypatch.setattr(sys, "argv", [*argv, *extra])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert "--refresh cannot be used with" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_init_refresh_requires_agent_instructions(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "init", "--refresh"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert "--refresh requires --agent-instructions" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_init_refresh_refuses_a_symbolic_link(monkeypatch, tmp_path, capsys):
    target = tmp_path / "target.md"
    target.write_text("keep")
    link = tmp_path / "AGENTS.md"
    link.symlink_to(target)
    argv = ["llm-preflight", "init", "--agent-instructions", str(link), "--refresh"]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert "symbolic link" in capsys.readouterr().err
    assert link.is_symlink()
    assert target.read_text() == "keep"


@pytest.mark.parametrize("name", ["benchmark.json", "other.JSON"])
def test_init_refresh_refuses_a_json_target(monkeypatch, tmp_path, capsys, name):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / name
    target.write_text('{"prompt": "keep"}\n')
    argv = ["llm-preflight", "init", "--agent-instructions", name, "--refresh"]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert "does not write to a .json file" in capsys.readouterr().err
    assert target.read_text() == '{"prompt": "keep"}\n'
    assert [path.name for path in tmp_path.iterdir()] == [name]


def test_init_refresh_leaves_a_current_block_alone(monkeypatch, tmp_path, capsys):
    instructions = tmp_path / "AGENTS.md"
    instructions.write_text(f"{init_command._INSTRUCTION_BLOCK}\n", encoding="utf-8")
    before = instructions.stat()
    argv = ["llm-preflight", "init", "--agent-instructions", str(instructions)]
    monkeypatch.setattr(sys, "argv", [*argv, "--refresh"])

    cli.main()

    assert "is current" in capsys.readouterr().out
    assert instructions.stat().st_ino == before.st_ino
    assert instructions.stat().st_mtime_ns == before.st_mtime_ns


def test_init_refresh_refuses_broken_markers(monkeypatch, tmp_path, capsys):
    instructions = tmp_path / "AGENTS.md"
    broken = f"{init_command.INSTRUCTION_BLOCK_START}\nkeep\n"
    instructions.write_text(broken)
    argv = ["llm-preflight", "init", "--agent-instructions", str(instructions)]
    monkeypatch.setattr(sys, "argv", [*argv, "--refresh"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert "incomplete or duplicate" in capsys.readouterr().err
    assert instructions.read_text() == broken


_CRLF_BLOCK = init_command._INSTRUCTION_BLOCK.replace("\n", "\r\n").encode()
_LF_BLOCK = init_command._INSTRUCTION_BLOCK.encode()
_OLD_CRLF_BLOCK = (
    f"{init_command.INSTRUCTION_BLOCK_START}\r\nold\r\n"
    f"{init_command.INSTRUCTION_BLOCK_END}"
).encode()


def _refresh_argv(instructions, mode="--refresh"):
    return ["llm-preflight", "init", "--agent-instructions", str(instructions), mode]


@pytest.mark.parametrize(
    ("before", "expected"),
    [
        (
            b"\xef\xbb\xbftop \xc3\xa9\r\n" + _OLD_CRLF_BLOCK + b"\r\nbottom\r\n",
            b"\xef\xbb\xbftop \xc3\xa9\r\n" + _CRLF_BLOCK + b"\r\nbottom\r\n",
        ),
        (
            b"\xef\xbb\xbf# Notes \xc3\xa9\r\n",
            b"\xef\xbb\xbf# Notes \xc3\xa9\r\n" + _CRLF_BLOCK + b"\r\n",
        ),
        (
            b"one\r\ntwo \xc3\xa9",
            b"one\r\ntwo \xc3\xa9\r\n" + _CRLF_BLOCK + b"\r\n",
        ),
    ],
)
def test_init_refresh_keeps_crlf_line_endings(monkeypatch, tmp_path, before, expected):
    instructions = tmp_path / "AGENTS.md"
    instructions.write_bytes(before)
    monkeypatch.setattr(sys, "argv", _refresh_argv(instructions))

    cli.main()

    assert instructions.read_bytes() == expected


def test_init_keeps_crlf_when_it_adds_the_block(monkeypatch, tmp_path):
    instructions = tmp_path / "AGENTS.md"
    instructions.write_bytes(b"# Notes\r\nkeep\r\n")
    argv = ["llm-preflight", "init", str(tmp_path / "benchmark.json")]
    argv += ["--agent-instructions", str(instructions)]
    monkeypatch.setattr(sys, "argv", argv)

    cli.main()

    added = b"# Notes\r\nkeep\r\n" + _CRLF_BLOCK + b"\r\n"
    assert instructions.read_bytes() == added

    monkeypatch.setattr(sys, "argv", [*argv, "--force"])
    cli.main()

    assert instructions.read_bytes() == added


def test_init_refresh_keeps_lf_where_the_platform_writes_crlf(monkeypatch, tmp_path):
    fdopen = os.fdopen

    def windows_fdopen(descriptor, mode="r", *args, **kwargs):
        if "b" not in mode:
            kwargs.setdefault("newline", "\r\n")
        return fdopen(descriptor, mode, *args, **kwargs)

    instructions = tmp_path / "AGENTS.md"
    instructions.write_bytes(b"# Notes\n")
    monkeypatch.setattr(init_command.os, "fdopen", windows_fdopen)
    monkeypatch.setattr(sys, "argv", _refresh_argv(instructions))

    cli.main()

    assert instructions.read_bytes() == b"# Notes\n" + _LF_BLOCK + b"\n"


@pytest.mark.parametrize(
    "content",
    [
        b"top\r\n" + _CRLF_BLOCK + b"\r\n",
        b"top\r\n" + _LF_BLOCK + b"\r\nbottom\r\n",
    ],
)
def test_init_reports_a_current_crlf_block_as_current(
    monkeypatch, tmp_path, capsys, content
):
    instructions = tmp_path / "AGENTS.md"
    instructions.write_bytes(content)
    before = instructions.stat()

    for mode in ("--check", "--refresh"):
        monkeypatch.setattr(sys, "argv", _refresh_argv(instructions, mode))
        cli.main()
        assert "is current" in capsys.readouterr().out

    assert instructions.read_bytes() == content
    assert instructions.stat().st_ino == before.st_ino
    assert instructions.stat().st_mtime_ns == before.st_mtime_ns


@pytest.mark.parametrize(
    ("before", "expected"),
    [
        (
            b"a\r\nlone\rcr\n" + _LF_BLOCK.replace(b"Run", b"Skip") + b"\nz\n",
            b"a\r\nlone\rcr\n" + _CRLF_BLOCK + b"\nz\n",
        ),
        (
            b"a\nlone\rcr\r\n" + _OLD_CRLF_BLOCK + b"\r\nz\r\n",
            b"a\nlone\rcr\r\n" + _LF_BLOCK + b"\r\nz\r\n",
        ),
    ],
)
def test_init_refresh_uses_the_first_line_ending_of_a_mixed_file(
    monkeypatch, tmp_path, before, expected
):
    instructions = tmp_path / "AGENTS.md"
    instructions.write_bytes(before)
    monkeypatch.setattr(sys, "argv", _refresh_argv(instructions))

    cli.main()

    assert instructions.read_bytes() == expected


def test_init_instruction_block_names_the_swap_target(monkeypatch, tmp_path):
    instructions = tmp_path / "AGENTS.md"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "init",
            str(tmp_path / "benchmark.json"),
            "--agent-instructions",
            str(instructions),
        ],
    )

    cli.main()

    words = " ".join(instructions.read_text().split())
    assert "`llm-preflight --audit-source . --to MODEL`" in words


def test_init_rewrites_only_its_managed_instruction_markers(monkeypatch, tmp_path):
    config_path = tmp_path / "benchmark.json"
    instructions = tmp_path / "AGENTS.md"
    before = "# User heading\n\n"
    after = "\n\n## User notes\nDo not change this.\n"
    instructions.write_text(
        before
        + init_command.INSTRUCTION_BLOCK_START
        + "\nold managed content\n"
        + init_command.INSTRUCTION_BLOCK_END
        + after
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "init",
            str(config_path),
            "--agent-instructions",
            str(instructions),
        ],
    )

    cli.main()

    updated = instructions.read_text()
    assert updated.startswith(before)
    assert updated.endswith(after)
    assert "old managed content" not in updated
    assert updated.count(init_command.INSTRUCTION_BLOCK_START) == 1
    assert updated.count(init_command.INSTRUCTION_BLOCK_END) == 1


def test_init_refuses_to_use_the_config_file_as_an_instruction_target(
    monkeypatch, tmp_path, capsys
):
    config_path = tmp_path / "benchmark.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "init",
            str(config_path),
            "--agent-instructions",
            str(config_path),
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert not config_path.exists()
    assert "must differ" in capsys.readouterr().err


def test_mock_only_shell_run_is_inconclusive_with_distinct_exit_code(tmp_path):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"ok","validation":{"exact":"ok"},'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "llm_preflight",
            str(config),
            "--json",
            "--no-save",
        ],
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 3
    assert json.loads(completed.stdout)["decision"]["state"] == "inconclusive"


def test_result_exit_code_fails_closed_for_an_unknown_decision_state():
    assert common.result_exit_code({"decision": {"state": "unexpected"}}) == 1


def test_init_provider_template_is_safe_and_writes_no_secret(monkeypatch, tmp_path):
    config_path = tmp_path / "benchmark.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "init",
            str(config_path),
            "--template",
            "provider",
            "--provider",
            "openai",
            "--model",
            "gpt-test",
            "--api-key-env",
            "TEST_OPENAI_KEY",
            "--write-env-example",
        ],
    )

    cli.main()

    config = json.loads(config_path.read_text())
    assert config["models"] == [
        {
            "name": "openai-gpt-test",
            "provider": "openai",
            "model": "gpt-test",
            "api_key_env": "TEST_OPENAI_KEY",
        }
    ]
    assert config["max_requests"] == 3
    assert config["save_responses"] == "failures"
    assert "load" not in config.get("profiles", [])
    assert 'TEST_OPENAI_KEY=""' in (tmp_path / ".env.example").read_text()
    assert "sk-test-secret" not in config_path.read_text()


def test_init_provider_template_can_reference_an_existing_env_file(
    monkeypatch, tmp_path
):
    config_path = tmp_path / "benchmark.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "init",
            str(config_path),
            "--template",
            "provider",
            "--provider",
            "openai",
            "--model",
            "gpt-test",
            "--api-key-env",
            "TEAM_OPENAI_KEY",
            "--env-file",
            "credentials/team.env",
        ],
    )

    cli.main()

    config = json.loads(config_path.read_text())
    assert config["env_file"] == "credentials/team.env"
    assert "TEAM_OPENAI_KEY=" not in config_path.read_text()


def test_init_provider_template_requires_complete_noninteractive_options(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "init",
            str(tmp_path / "benchmark.json"),
            "--template",
            "provider",
            "--provider",
            "openai",
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert "--model and --api-key-env" in capsys.readouterr().err


def test_init_force_replaces_only_the_requested_config(monkeypatch, tmp_path):
    config_path = tmp_path / "benchmark.json"
    config_path.write_text('{"prompt":"old"}\n')
    sibling = tmp_path / "keep.txt"
    sibling.write_text("keep\n")
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "init", str(config_path), "--force"],
    )

    cli.main()

    assert json.loads(config_path.read_text())["name"] == "first-run"
    assert sibling.read_text() == "keep\n"


def test_init_force_refuses_a_symlink_destination(monkeypatch, tmp_path, capsys):
    target = tmp_path / "keep.json"
    target.write_text('{"prompt":"keep"}\n')
    config_path = tmp_path / "benchmark.json"
    config_path.symlink_to(target)
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "init", str(config_path), "--force"],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert target.read_text() == '{"prompt":"keep"}\n'
    assert "symbolic link" in capsys.readouterr().err


def test_pricing_refresh_requires_write_before_mutating(monkeypatch, tmp_path, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"ok","models":[{"provider":"openrouter","model":"vendor/model"}]}'
    )
    config.chmod(0o644)
    monkeypatch.setattr(
        "llm_preflight.catalog.discover_models",
        lambda source, *_: [
            {
                "provider": "openrouter",
                "model": "vendor/model",
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
            }
        ],
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "pricing-refresh", str(config), "--json"]
    )
    cli.main()
    assert (
        json.loads(config.read_text())["models"][0].get("input_cost_per_million")
        is None
    )
    preview = json.loads(capsys.readouterr().out)
    assert preview["written"] is False
    assert preview["pricing_coverage"]["summary"] == {
        "selected": 1,
        "billable": 1,
        "exempt": 0,
        "priced": 1,
        "undated": 0,
        "stale": 0,
        "unknown": 0,
    }
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "pricing-refresh", str(config), "--write"]
    )
    cli.main()
    assert (
        json.loads(config.read_text())["models"][0]["pricing_metadata"]["source"]
        == "live catalog"
    )
    assert config.stat().st_mode & 0o777 == 0o644


def test_pricing_refresh_mock_and_offline_never_discover_models(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text('{"prompt":"ok","models":[{"provider":"mock","model":"local"}]}')
    monkeypatch.setattr(
        "llm_preflight.catalog.discover_models",
        lambda *_: pytest.fail("network discovery"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "pricing-refresh", str(config), "--offline", "--json"],
    )

    cli.main()

    assert json.loads(capsys.readouterr().out)["changes"] == []


@pytest.mark.parametrize(
    ("refused", "message"),
    [
        ({"base_url": "https://localhost/v1"}, "public host"),
        ({"include": "("}, "invalid include regex"),
        ({"exclude": "["}, "invalid exclude regex"),
    ],
    ids=["base-url", "include", "exclude"],
)
def test_pricing_refresh_reads_no_source_when_a_later_one_is_refused(
    monkeypatch, tmp_path, capsys, refused, message
):
    sent: list = []
    monkeypatch.setattr("llm_preflight.catalog.open_public_url", sent.append)
    good = {"provider": "openrouter", "limit": 1}
    config = tmp_path / "benchmark.json"
    text = json.dumps({"prompt": "ok", "discovery": [good, {**good, **refused}]})
    config.write_text(text)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "pricing-refresh", str(config), "--write"]
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    assert message in capsys.readouterr().err
    assert sent == []
    assert config.read_text() == text


def test_pricing_refresh_reads_a_source_whose_key_is_unset(
    monkeypatch, tmp_path, capsys
):
    read: list = []
    monkeypatch.delenv("UNSET_REFRESH_KEY", raising=False)
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json",
        lambda url, key_env, headers: read.append(key_env) or {"data": []},
    )
    source = {
        "provider": "openrouter",
        "limit": 1,
        "api_key_env": "UNSET_REFRESH_KEY",  # pragma: allowlist secret
    }
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps({"prompt": "ok", "discovery": [source]}))
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "pricing-refresh", str(config), "--json"]
    )

    cli.main()

    assert read == [None]
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_pricing_refresh_offline_ignores_a_bad_discovery_regex(
    monkeypatch, tmp_path, capsys
):
    sent: list = []
    monkeypatch.setattr("llm_preflight.catalog.open_public_url", sent.append)
    source = {"provider": "openrouter", "limit": 1, "include": "("}
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps({"prompt": "ok", "discovery": [source]}))
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "pricing-refresh", str(config), "--offline", "--json"],
    )

    cli.main()

    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert sent == []


def test_pricing_refresh_reports_duplicate_model_rows_without_cross_contamination(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"ok","models":['
        '{"provider":"openai_compatible","model":"same-id",'
        '"input_cost_per_million":1,"output_cost_per_million":2,'
        '"pricing_metadata":{"source":"user override","as_of":"2026-08-01"}},'
        '{"provider":"openai_compatible","model":"same-id"}]}'
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "pricing-refresh", str(config), "--offline", "--json"],
    )

    cli.main()

    coverage = json.loads(capsys.readouterr().out)["pricing_coverage"]
    assert [entry["status"] for entry in coverage["models"]] == ["priced", "unknown"]


def _run_pricing_refresh(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "pricing-refresh", *args])
    cli.main()


def _openrouter_catalog(*_):
    return [
        {
            "provider": "openrouter",
            "model": "vendor/model",
            "input_cost_per_million": 1,
            "output_cost_per_million": 2,
        }
    ]


@pytest.mark.parametrize("write", [False, True], ids=["preview", "write"])
def test_pricing_refresh_keeps_an_owner_price(monkeypatch, tmp_path, capsys, write):
    config = tmp_path / "benchmark.json"
    prices = {
        "input_cost_per_million": 5,
        "output_cost_per_million": 10,
        "cached_input_cost_per_million": 4.0,
    }
    row = {"provider": "openrouter", "model": "vendor/model", **prices}
    config.write_text(json.dumps({"prompt": "ok", "models": [row]}))
    before = config.read_text()
    monkeypatch.setattr("llm_preflight.catalog.discover_models", _openrouter_catalog)
    args = [str(config), "--json", *(["--write"] if write else [])]

    _run_pricing_refresh(monkeypatch, *args)

    assert json.loads(capsys.readouterr().out)["changes"] == []
    if not write:
        assert config.read_text() == before
        return
    assert json.loads(config.read_text())["models"] == [
        {**row, "pricing_metadata": {"source": "user override"}}
    ]
    saved = config.read_text()
    _run_pricing_refresh(monkeypatch, *args)
    assert json.loads(capsys.readouterr().out)["changes"] == []
    assert config.read_text() == saved


@pytest.mark.parametrize("write", [False, True], ids=["preview", "write"])
def test_pricing_refresh_keeps_owner_tiers(monkeypatch, tmp_path, capsys, write):
    config = tmp_path / "benchmark.json"
    tiers = [
        {
            "up_to_input_tokens": 1000,
            "input_cost_per_million": 5,
            "output_cost_per_million": 10,
        },
        {"input_cost_per_million": 6, "output_cost_per_million": 12},
    ]
    row = {"provider": "openrouter", "model": "vendor/model", "pricing_tiers": tiers}
    config.write_text(json.dumps({"prompt": "ok", "models": [row]}))
    before = config.read_text()
    monkeypatch.setattr("llm_preflight.catalog.discover_models", _openrouter_catalog)
    args = [str(config), "--json", *(["--write"] if write else [])]

    _run_pricing_refresh(monkeypatch, *args)

    assert json.loads(capsys.readouterr().out)["changes"] == []
    if not write:
        assert config.read_text() == before
        return
    assert json.loads(config.read_text())["models"] == [row]
    saved = config.read_text()
    _run_pricing_refresh(monkeypatch, *args)
    assert json.loads(capsys.readouterr().out)["changes"] == []
    assert config.read_text() == saved


_BUNDLED_TIERS = [{"input_cost_per_million": 7, "output_cost_per_million": 11}]
_IGNORED_OWNER_ROWS = [
    {"provider": "openai", "model": "gpt-5.5", "pricing_tiers": _BUNDLED_TIERS},
    {"provider": "openai", "model": "gpt-4.1", "pricing_tiers": _BUNDLED_TIERS},
    {"provider": "openai", "model": "gpt-5.5", "input_cost_per_million": 7},
    {"provider": "openai", "model": "gpt-4.1", "cached_input_cost_per_million": 7},
    {
        "provider": "openai",
        "model": "gpt-5.5",
        "base_url": "https://proxy.example.com/v1",
        "pricing_tiers": _BUNDLED_TIERS,
    },
    {
        "provider": "openai",
        "model": "gpt-4.1",
        "cache_write_input_cost_per_million": 7,
    },
]


@pytest.mark.parametrize(
    "flags",
    [[], ["--write"], ["--write", "--json"]],
    ids=["preview", "write", "write-json"],
)
@pytest.mark.parametrize(
    "row",
    _IGNORED_OWNER_ROWS,
    ids=[
        "tiers",
        "untiered",
        "input-only",
        "cached-only",
        "other-base-url",
        "write-only",
    ],
)
def test_pricing_refresh_keeps_owner_prices_a_bundled_price_ignores(
    monkeypatch, tmp_path, capsys, row, flags
):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps({"prompt": "ok", "models": [row]}))
    args = [str(config), "--offline", *flags]

    _run_pricing_refresh(monkeypatch, *args)

    output = capsys.readouterr().out
    if "--json" in flags:
        assert json.loads(output)["changes"] == []
    else:
        assert output == "Pricing changes: 0\n"
    assert json.loads(config.read_text())["models"] == [row]
    saved = config.read_text()
    _run_pricing_refresh(monkeypatch, *args)
    assert config.read_text() == saved


def test_pricing_refresh_keeps_owner_tiers_behind_an_alias(monkeypatch, tmp_path):
    config = tmp_path / "alias.json"
    owned = _IGNORED_OWNER_ROWS[0]
    plain = {"provider": "openai", "model": "gpt-4.1"}
    config.write_text(
        json.dumps(
            {"prompt": "ok", "aliases": {"mine": owned}, "models": ["mine", plain]}
        )
    )

    _run_pricing_refresh(monkeypatch, str(config), "--offline", "--write")

    saved = json.loads(config.read_text())
    assert saved["aliases"] == {"mine": owned}
    assert saved["models"][0] == "mine"
    assert saved["models"][1]["pricing_metadata"]["source"] == "official snapshot"


def test_kept_owner_tiers_still_warn_and_price_as_before(
    monkeypatch, tmp_path, snapshot_review_day
):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps({"prompt": "ok", "models": _IGNORED_OWNER_ROWS[:2]}))
    before = planning.dry_run_plan(load_config(config))

    _run_pricing_refresh(monkeypatch, str(config), "--offline", "--write")
    after = planning.dry_run_plan(load_config(config))

    assert [w["code"] for w in after["pricing_warnings"]] == [
        "owner_price_ignored",
        "owner_price_ignored",
    ]
    assert after["pricing_warnings"] == before["pricing_warnings"]
    assert after["maximum_estimated_cost_usd"] == before["maximum_estimated_cost_usd"]


def test_pricing_refresh_offline_resolves_alias_models(monkeypatch, tmp_path, capsys):
    config = tmp_path / "alias.json"
    config.write_text(
        '{"prompt":"Say ok.","aliases":{"fast":{"provider":"mock","model":"local"}},'
        '"models":["fast"]}'
    )

    _run_pricing_refresh(monkeypatch, str(config), "--offline", "--json")

    payload = json.loads(capsys.readouterr().out)
    assert [m["model"] for m in payload["pricing_coverage"]["models"]] == ["local"]


def test_pricing_refresh_prices_mixed_alias_and_inline_rows(
    monkeypatch, tmp_path, capsys
):
    inline = '{"provider":"openai_compatible","model":"same-id"}'
    mixed = tmp_path / "mixed.json"
    mixed.write_text(
        '{"prompt":"ok","aliases":{"fast":{"provider":"mock","model":"local"}},'
        f'"models":["fast",{inline}]}}'
    )
    plain = tmp_path / "plain.json"
    plain.write_text(f'{{"prompt":"ok","models":[{inline}]}}')

    _run_pricing_refresh(monkeypatch, str(mixed), "--offline", "--json")
    mixed_models = json.loads(capsys.readouterr().out)["pricing_coverage"]["models"]
    _run_pricing_refresh(monkeypatch, str(plain), "--offline", "--json")
    plain_models = json.loads(capsys.readouterr().out)["pricing_coverage"]["models"]

    assert [m["model"] for m in mixed_models] == ["local", "same-id"]
    assert mixed_models[1]["status"] == plain_models[0]["status"]


def test_pricing_refresh_write_updates_alias_definition_and_keeps_alias_names(
    monkeypatch, tmp_path
):
    config = tmp_path / "alias.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "ok",
                "aliases": {
                    "fast": {"provider": "openrouter", "model": "vendor/model"},
                    "unused": {"provider": "mock", "model": "local"},
                },
                "models": [
                    "fast",
                    {"provider": "openrouter", "model": "vendor/model"},
                ],
            }
        )
    )
    monkeypatch.setattr("llm_preflight.catalog.discover_models", _openrouter_catalog)

    _run_pricing_refresh(monkeypatch, str(config), "--write")

    written = json.loads(config.read_text())
    assert written["models"][0] == "fast"
    assert written["aliases"]["fast"]["pricing_metadata"]["source"] == "live catalog"
    assert written["aliases"]["fast"]["input_cost_per_million"] == 1
    assert written["models"][1]["pricing_metadata"]["source"] == "live catalog"
    assert written["aliases"]["unused"] == {"provider": "mock", "model": "local"}


def test_pricing_refresh_alias_used_twice_is_priced_twice_and_written_once(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "alias.json"
    config.write_text(
        '{"prompt":"ok","aliases":{"fast":{"provider":"openrouter",'
        '"model":"vendor/model"}},"models":["fast","fast"]}'
    )
    monkeypatch.setattr("llm_preflight.catalog.discover_models", _openrouter_catalog)

    _run_pricing_refresh(monkeypatch, str(config), "--write", "--json")

    payload = json.loads(capsys.readouterr().out)
    assert len(payload["pricing_coverage"]["models"]) == 2
    written = json.loads(config.read_text())
    assert written["models"] == ["fast", "fast"]
    assert written["aliases"]["fast"]["input_cost_per_million"] == 1


@pytest.mark.parametrize(
    "alias", ['"x"', '{"provider":"mock"}'], ids=["string", "no-model"]
)
def test_pricing_refresh_rejects_bad_alias_as_config_error(
    monkeypatch, tmp_path, capsys, alias
):
    text = f'{{"prompt":"ok","aliases":{{"fast":{alias}}},"models":["fast"]}}'
    config = tmp_path / "alias.json"
    config.write_text(text)

    with pytest.raises(SystemExit) as exc_info:
        _run_pricing_refresh(monkeypatch, str(config), "--offline", "--write")

    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "aliases.fast" in err
    assert "Traceback" not in err
    assert config.read_text() == text


def test_pricing_refresh_unknown_alias_string_stays_config_error(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "alias.json"
    config.write_text('{"prompt":"ok","aliases":{},"models":["ghost"]}')

    with pytest.raises(SystemExit) as exc_info:
        _run_pricing_refresh(monkeypatch, str(config), "--offline")

    assert exc_info.value.code == 2
    assert "Traceback" not in capsys.readouterr().err


def test_init_mock_rejects_env_example_without_mutating_files(
    monkeypatch, tmp_path, capsys
):
    config_path = tmp_path / "benchmark.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "init", str(config_path), "--write-env-example"],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert not config_path.exists()
    assert not (tmp_path / ".env.example").exists()
    assert "requires --template provider" in capsys.readouterr().err


def test_init_validates_env_example_destination_before_writing_config(
    monkeypatch, tmp_path, capsys
):
    config_path = tmp_path / "benchmark.json"
    env_example = tmp_path / ".env.example"
    env_example.write_text("EXISTING=1\n")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "init",
            str(config_path),
            "--template",
            "provider",
            "--provider",
            "openai",
            "--model",
            "gpt-test",
            "--api-key-env",
            "TEST_KEY",
            "--write-env-example",
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert not config_path.exists()
    assert env_example.read_text() == "EXISTING=1\n"
    assert "already exists" in capsys.readouterr().err


def test_init_force_preserves_existing_config_when_rendering_fails(
    monkeypatch, tmp_path
):
    config_path = tmp_path / "benchmark.json"
    config_path.write_text('{"prompt":"keep"}\n')
    monkeypatch.setattr(
        "json.dump",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("write failed")),
    )

    with pytest.raises(OSError, match="write failed"):
        common.write_json(config_path, {"prompt": "new"}, force=True)

    assert config_path.read_text() == '{"prompt":"keep"}\n'


def test_init_fails_cleanly_without_hard_link_support(monkeypatch, tmp_path, capsys):
    config_path = tmp_path / "benchmark.json"

    def _unsupported(source, destination):
        raise OSError("hard links are not supported")

    monkeypatch.setattr("os.link", _unsupported)
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "init", str(config_path)])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert "hard links are not supported" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("data", [None, [{}], [{"id": None}], "x"])
@pytest.mark.parametrize(
    ("command", "options", "code"),
    [
        ([], [], 2),
        ([], ["--dry-run"], 2),
        ([], ["--catalog"], 2),
        ([], ["--pricing-check"], 2),
        ([], ["--doctor"], 1),
        (["pricing-refresh"], [], 2),
        (["pricing-refresh"], ["--write"], 2),
    ],
)
def test_malformed_openrouter_listing_is_one_error_line(
    monkeypatch, tmp_path, capsys, data, command, options, code
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json", lambda *args, **kwargs: {"data": data}
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    config = tmp_path / "benchmark.json"
    text = json.dumps(
        {"prompt": "ok", "discovery": [{"provider": "openrouter", "limit": 1}]}
    )
    config.write_text(text)
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *command, str(config), *options])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == code
    captured = capsys.readouterr()
    output = captured.out + captured.err
    lines = [line for line in output.splitlines() if "openrouter catalog" in line]
    assert len(lines) == 1
    assert "Traceback" not in output
    assert config.read_text() == text
    assert not (tmp_path / "results").exists()


def test_main_catalog_prints_safe_json(monkeypatch, tmp_path, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text('{"prompt":"hello","models":[{"model":"fake"}]}')
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda value, **_: [{"model": "fake", "headers": {"Authorization": "secret"}}],
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--catalog"])
    cli.main()
    output = json.loads(capsys.readouterr().out)
    assert output == [{"model": "fake"}]


def test_main_runs_benchmark_saves_and_prints_console_report(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"model":"fake","base_url":"https://api.example.com/v1"}]}'
    )
    result = {"models": [{"summary": {"failed": 0}}], "decision": {"state": "pass"}}
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark", lambda *args, **kwargs: result
    )
    monkeypatch.setattr(
        "llm_preflight.runner.save_result", lambda *args: tmp_path / "result.json"
    )
    monkeypatch.setattr(
        "llm_preflight.reporting.console_report", lambda *args, **kwargs: "rendered"
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config)])
    cli.main()
    captured = capsys.readouterr()
    assert captured.out.strip() == "rendered"
    assert "Saved raw result" in captured.err


def test_main_json_output_redacts_result_boundary(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"model":"fake","base_url":"https://api.example.com/v1"}]}'
    )
    result = {
        "models": [{"summary": {"failed": 0}}],
        "decision": {"state": "pass"},
        "source_config": {"api_token": "json-output-redaction-secret"},
    }
    saved = {}

    def fake_save(value, output_dir):
        saved.update(value)
        return tmp_path / "result.json"

    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark", lambda *args, **kwargs: result
    )
    monkeypatch.setattr("llm_preflight.runner.save_result", fake_save)
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--json"])

    cli.main()

    assert "json-output-redaction-secret" not in capsys.readouterr().out
    assert saved["source_config"]["api_token"] == "[REDACTED]"


def test_main_smoke_defaults_to_failed_response_retention(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"model":"fake","base_url":"https://api.example.com/v1"}]}'
    )
    captured = {}
    result = {"models": [{"summary": {"failed": 0}}], "decision": {"state": "pass"}}

    def fake_run(value, **kwargs):
        captured.update(value)
        return result

    monkeypatch.setattr("llm_preflight.runner.run_benchmark", fake_run)
    monkeypatch.setattr(
        "llm_preflight.runner.save_result", lambda *args: tmp_path / "result.json"
    )
    monkeypatch.setattr(
        "llm_preflight.reporting.console_report", lambda *args, **kwargs: "rendered"
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--smoke"])

    cli.main()

    assert captured["save_responses"] == "failures"


def test_main_dry_run_prints_resolved_plan_without_running(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"provider":"openai","model":"fake",'
        '"input_cost_per_million":1,"output_cost_per_million":2,'
        '"pricing_metadata":{"source":"user override","as_of":"2026-08-11"}}],'
        '"presets":["low-latency"],"warmups":0}'
    )

    def fail_run(*args, **kwargs):
        raise AssertionError("dry-run must not run benchmark")

    monkeypatch.setattr("llm_preflight.runner.run_benchmark", fail_run)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--json"]
    )

    cli.main()
    output = json.loads(capsys.readouterr().out)
    assert output["models"][0]["provider"] == "openai"
    assert output["models"][0]["model"] == "fake"
    assert output["models"][0]["input_cost_per_million"] == 1
    assert "headers" not in output["models"][0]
    assert output["tests"] == ["config prompt"]
    assert output["test_breakdown"] == [
        {
            "name": "config prompt",
            "requests_per_model": 5,
            "details": "5 repetitions",
            "prompt_sha256": hashlib.sha256(b"hello").hexdigest(),
            "validation_sha256": value_fingerprint({"type": "nonempty"}),
        }
    ]
    assert output["requests"] == 5
    assert output["possible_requests"] == 10
    assert output["estimated_cost_usd"] == 0.002565
    assert output["presets"] == ["low-latency"]
    assert output["request"]["max_output_tokens"] == 256
    assert output["stop_on"] == "none"
    assert output["pricing_warnings"] == []
    assert output["configuration_warnings"] == []
    assert output["pricing_coverage"]["summary"]["priced"] == 1


def test_main_dry_run_refuses_a_provider_options_output_limit(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"provider":"openai","model":"gpt-4.1"}],'
        '"request":{"provider_options":{"max_completion_tokens":32000}}}'
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--dry-run"])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    assert "request.max_output_tokens" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("model_extra", "field"),
    [
        ({"api_key_env": "CUSTOM_KEY"}, "api_key_env"),  # pragma: allowlist secret
        (
            {"headers": {"X-Api-Key": "x"}},
            "headers.X-Api-Key",
        ),  # pragma: allowlist secret
    ],
)
def test_main_dry_run_refuses_a_credential_over_http(
    monkeypatch, tmp_path, capsys, model_extra, field
):
    config = tmp_path / "benchmark.json"
    model = {
        "provider": "openai_compatible",
        "model": "m",
        "base_url": "http://api.example.test/v1",
        **model_extra,
    }
    config.write_text(json.dumps({"prompt": "hello", "models": [model]}))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--dry-run"])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    assert f"a credential is sent ({field})" in capsys.readouterr().err


def test_main_dry_run_refuses_several_completions(monkeypatch, tmp_path, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"provider":"openai","model":"gpt-4.1"}],'
        '"request":{"provider_options":{"n":4}}}'
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--dry-run"])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    assert "provider_options n must be 1" in capsys.readouterr().err


def test_main_dry_run_prints_human_readable_plan_by_default(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"name":"starter","prompt":"hello","models":[{"provider":"mock",'
        '"model":"local","response":"ok"}],"warmups":0}'
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--dry-run"])

    cli.main()

    output = capsys.readouterr().out
    assert "=== RUN PLAN ===" in output
    assert "Benchmark: starter" in output
    assert "Models: mock:local" in output
    assert "Tests: config prompt" in output
    assert "Requests: 5 nominal; up to 10 with 2 attempts" in output
    assert "Cost: unavailable" in output
    assert "Stop on: never" in output


def test_dry_run_plans_configured_profiles_given_as_a_list():
    config = {
        "prompt": "hi",
        "models": [{"provider": "mock", "model": "local"}],
        "suite_repetitions": 1,
        "warmups": 0,
    }

    listed = planning.dry_run_plan(
        {**config, "profiles": ["classification", "reasoning"]}
    )
    joined = planning.dry_run_plan({**config, "profiles": "classification,reasoning"})

    assert listed["tests"] == joined["tests"]
    assert listed["requests"] == joined["requests"]


def test_owner_tiers_on_untiered_row_do_not_lower_the_dry_run_cap():
    config = {
        "prompt": "hi",
        "models": [
            {
                "provider": "openai",
                "model": "gpt-4.1",
                "pricing_tiers": [
                    {"input_cost_per_million": 0.0, "output_cost_per_million": 0.0}
                ],
            }
        ],
        "max_estimated_cost_usd": 0.0001,
        "suite_repetitions": 1,
        "warmups": 0,
    }

    plan = planning.dry_run_plan(config)

    assert plan["maximum_estimated_cost_usd"] > 0
    assert plan["budget_limits"]["violations"]
    assert "owner_price_ignored" in {w["code"] for w in plan["pricing_warnings"]}


def test_dry_run_summarizes_large_model_and_pricing_lists():
    plan = {
        "benchmark": "catalog",
        "models": [
            {"provider": "openai", "model": f"gpt-{index}"} for index in range(12)
        ],
        "tests": ["config prompt"],
        "requests": 12,
        "possible_requests": 24,
        "retry_max_attempts": 2,
        "estimated_cost_usd": None,
        "maximum_estimated_cost_usd": None,
        "pricing_warnings": [
            {"model": f"gpt-{index}", "message": "pricing is unknown"}
            for index in range(12)
        ],
        "configuration_warnings": [],
        "save_responses": False,
        "stop_on": "none",
    }

    output = reporting.format_dry_run_plan(plan)

    assert "Models: 12 selected (openai: 12)" in output
    assert "gpt-11" not in output
    assert "Pricing warnings: 12 models need pricing review." in output
    assert "... and 2 more" in output


def test_dry_run_prints_pricing_coverage_remediation():
    plan = {
        "benchmark": "pricing",
        "models": [{"provider": "gemini", "model": "new-model"}],
        "tests": ["config prompt"],
        "requests": 1,
        "possible_requests": 1,
        "retry_max_attempts": 1,
        "estimated_cost_usd": None,
        "maximum_estimated_cost_usd": None,
        "pricing_warnings": [],
        "configuration_warnings": [],
        "pricing_coverage": {
            "summary": {
                "selected": 1,
                "billable": 1,
                "exempt": 0,
                "priced": 0,
                "stale": 0,
                "unknown": 1,
            },
            "models": [
                {
                    "provider": "gemini",
                    "model": "new-model",
                    "status": "unknown",
                    "remediation": "add a reviewed direct-provider price override or update the official snapshot",
                }
            ],
        },
        "save_responses": False,
        "stop_on": "none",
    }

    output = reporting.format_dry_run_plan(plan)

    assert (
        "Pricing coverage: 0/1 billable selected models have dated current pricing."
        in output
    )
    assert (
        "gemini/new-model (unknown): add a reviewed direct-provider price override"
        in output
    )


def test_dry_run_uses_coverage_instead_of_repeating_pricing_warnings():
    plan = {
        "benchmark": "pricing",
        "models": [{"provider": "openai", "model": "old-model"}],
        "tests": ["config prompt"],
        "requests": 1,
        "possible_requests": 1,
        "retry_max_attempts": 1,
        "estimated_cost_usd": None,
        "maximum_estimated_cost_usd": None,
        "pricing_warnings": [
            {"model": "old-model", "message": "official pricing snapshot is stale"}
        ],
        "configuration_warnings": [],
        "pricing_coverage": {
            "summary": {
                "selected": 1,
                "billable": 1,
                "exempt": 0,
                "priced": 0,
                "undated": 0,
                "stale": 1,
                "unknown": 0,
            },
            "models": [
                {
                    "provider": "openai",
                    "model": "old-model",
                    "status": "stale",
                    "remediation": "upgrade llm-preflight",
                }
            ],
        },
        "save_responses": False,
        "stop_on": "none",
    }

    output = reporting.format_dry_run_plan(plan)

    assert "Pricing warnings:" not in output
    assert output.count("(stale)") == 1


def test_main_dry_run_includes_pricing_warnings(monkeypatch, tmp_path, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"provider":"openai_compatible",'
        '"model":"local","base_url":"https://api.example.com/v1"}],"warmups":0}'
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--json"]
    )

    cli.main()

    output = json.loads(capsys.readouterr().out)
    assert output["pricing_warnings"][0]["message"] == "pricing is unknown"


def test_main_dry_run_warns_when_json_preset_includes_anthropic(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","presets":["json"],"models":[{"provider":"anthropic",'
        '"model":"claude-test"}],"warmups":0}'
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--json"]
    )

    cli.main()

    output = json.loads(capsys.readouterr().out)
    assert output["configuration_warnings"][0]["provider"] == "anthropic"
    assert (
        "cannot request Anthropic JSON mode"
        in output["configuration_warnings"][0]["message"]
    )


def test_main_pricing_check_exits_nonzero_for_unknown_pricing(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"provider":"openai_compatible","model":"local"}]}'
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--pricing-check"])

    try:
        cli.main()
    except SystemExit as exc:
        assert exc.code == 1
    else:
        raise AssertionError("expected pricing check to fail")

    output = json.loads(capsys.readouterr().out)
    assert output["ok"] is False
    assert output["warnings"][0]["message"] == "pricing is unknown"
    assert output["summary"] == {
        "selected": 1,
        "billable": 1,
        "exempt": 0,
        "priced": 0,
        "undated": 0,
        "stale": 0,
        "unknown": 1,
    }
    assert output["models"][0]["remediation"] == (
        "add a reviewed direct-provider price override or update the official snapshot"
    )


_LIMITED_TIER_MODEL = {
    "provider": "openai_compatible",
    "model": "local",
    "base_url": "https://api.example.com/v1",
    "pricing_tiers": [
        {
            "up_to_input_tokens": 1000,
            "input_cost_per_million": 1,
            "output_cost_per_million": 2,
        }
    ],
}


def _limited_tier_model(reviewed):
    """A tier price up to 1000 input tokens and none above it."""
    metadata = {"source": "user override", "as_of": reviewed.isoformat()}
    return {**_LIMITED_TIER_MODEL, "pricing_metadata": metadata}


def test_pricing_check_fails_when_the_last_tier_has_a_limit_and_no_own_price(
    monkeypatch, tmp_path, capsys, snapshot_review_day
):
    model = _limited_tier_model(snapshot_review_day)
    config = _capped_config(tmp_path, max_requests=6, models=[model])

    code, out, _ = _cap_cli(monkeypatch, capsys, str(config), "--pricing-check")

    assert code == 1
    assert json.loads(out)["models"][0]["status"] == "unknown"


def test_strict_dry_run_refuses_a_limited_last_tier_without_own_price(
    monkeypatch, tmp_path, capsys, snapshot_review_day
):
    config = _capped_config(
        tmp_path,
        max_requests=6,
        require_current_pricing=True,
        models=[_limited_tier_model(snapshot_review_day)],
    )

    code, _, err = _cap_cli(
        monkeypatch, capsys, str(config), "--dry-run", "--no-env-file"
    )

    assert code == 2
    assert "pricing coverage is incomplete" in err


def test_pricing_check_prices_gemini_4_neon(
    monkeypatch, tmp_path, capsys, snapshot_review_day
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"provider":"gemini","model":"gemini-4-neon"}]}'
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--pricing-check"])

    cli.main()

    output = json.loads(capsys.readouterr().out)
    assert output["ok"] is True
    assert output["summary"]["priced"] == 1 and output["summary"]["unknown"] == 0


def test_main_pricing_check_allows_undated_override_unless_current_pricing_is_required(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"provider":"openai_compatible",'
        '"model":"local","input_cost_per_million":1,"output_cost_per_million":2,'
        '"pricing_metadata":{"source":"user override"}}]}'
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--pricing-check"])

    cli.main()

    assert json.loads(capsys.readouterr().out)["ok"] is True
    config.write_text(
        '{"prompt":"hello","require_current_pricing":true,"models":['
        '{"provider":"openai_compatible","model":"local",'
        '"input_cost_per_million":1,"output_cost_per_million":2,'
        '"pricing_metadata":{"source":"user override"}}]}'
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--pricing-check"])

    with pytest.raises(SystemExit, match="1"):
        cli.main()

    output = json.loads(capsys.readouterr().out)
    assert output["models"][0]["status"] == "undated"
    assert output["enforcement_ok"] is False


def test_main_dry_run_redacts_secrets(monkeypatch, tmp_path, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"provider":"openai_compatible",'
        '"model":"fake","base_url":"https://example.test",'
        '"headers":{"Authorization":"Bearer dry-run-redaction-secret"},'
        '"_api_token":"dry-run-redaction-secret"}],'
        '"request":{"temperature":0,"_metadata_token":"dry-run-redaction-secret",'
        '"system_prompt":"obey sk-alpha"}}'
    )

    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--json"]
    )

    cli.main()

    output = capsys.readouterr().out
    assert "dry-run-redaction-secret" not in output
    assert "sk-alpha" not in output
    parsed = json.loads(output)
    assert parsed["models"][0]["_api_token"] == "[REDACTED]"
    assert parsed["request"]["_metadata_token"] == "[REDACTED]"


def test_main_can_skip_default_env_file(monkeypatch, tmp_path):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"model":"fake","base_url":"https://api.example.com/v1"}]}'
    )
    env_file = tmp_path / ".env.production"
    env_file.write_text("GEMINI_API_KEY=no-env-file-redaction-secret\n")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--no-env-file"]
    )

    cli.main()

    assert "GEMINI_API_KEY" not in __import__("os").environ


def test_main_can_load_explicit_env_file(monkeypatch, tmp_path):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"model":"fake","base_url":"https://api.example.com/v1"}]}'
    )
    env_file = tmp_path / "custom.env"
    env_file.write_text("GEMINI_API_KEY=explicit-env-file-test-value\n")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--dry-run", "--env-file", str(env_file)],
    )

    cli.main()

    assert __import__("os").environ["GEMINI_API_KEY"] == "explicit-env-file-test-value"


def test_main_quick_loads_default_env_file_from_current_directory(
    monkeypatch, tmp_path
):
    env_file = tmp_path / ".env.production"
    env_file.write_text("GEMINI_API_KEY=quick-env-file-test-value\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "--quick",
            "hello",
            "--models",
            "openai:fake",
            "--dry-run",
        ],
    )

    cli.main()

    assert __import__("os").environ["GEMINI_API_KEY"] == "quick-env-file-test-value"


def test_main_quick_can_skip_default_env_file(monkeypatch, tmp_path):
    env_file = tmp_path / ".env.production"
    env_file.write_text("GEMINI_API_KEY=quick-no-env-file-test-value\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "--quick",
            "hello",
            "--models",
            "openai:fake",
            "--dry-run",
            "--no-env-file",
        ],
    )

    cli.main()

    assert "GEMINI_API_KEY" not in __import__("os").environ


def test_main_stop_on_api_error_sets_config(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"model":"fake","base_url":"https://api.example.com/v1"}]}'
    )
    captured = {}
    result = {"models": [{"summary": {"failed": 0}}], "decision": {"state": "pass"}}

    def fake_run(value, **kwargs):
        captured.update(value)
        return result

    monkeypatch.setattr("llm_preflight.runner.run_benchmark", fake_run)
    monkeypatch.setattr(
        "llm_preflight.runner.save_result", lambda *args: tmp_path / "result.json"
    )
    monkeypatch.setattr(
        "llm_preflight.reporting.console_report", lambda *args, **kwargs: "rendered"
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--stop-on", "api-error"]
    )

    cli.main()

    assert captured["stop_on"] == "api-error"
    assert capsys.readouterr().out.strip() == "rendered"


def test_main_dry_run_explains_all_tests_load_expansion(monkeypatch, tmp_path, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"provider":"openai","model":"fake"}],"warmups":0}'
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--tests", "all", "--dry-run", "--json"],
    )

    cli.main()

    output = json.loads(capsys.readouterr().out)
    load = next(
        item
        for item in output["test_breakdown"]
        if item["name"] == "concurrency-health-check"
    )
    assert load == {
        "name": "concurrency-health-check",
        "requests_per_model": 16,
        "details": "load levels: c1=1, c5=5, c10=10",
    }
    assert output["requests"] == 34


@pytest.mark.usefixtures("own_results")
def test_main_json_with_baseline_emits_one_parseable_document(
    tmp_path, monkeypatch, capsys
):
    config = tmp_path / "benchmark.json"
    baseline = tmp_path / "baseline.json"
    config.write_text(
        '{"prompt":"Reply with ok.","models":[{"provider":"mock","model":"local"}]}'
    )
    baseline.write_text('{"models": []}')
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(config),
            "--baseline",
            str(baseline),
            "--json",
            "--no-save",
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 3
    output = json.loads(capsys.readouterr().out)
    assert output["baseline_diff"]["ok"] is False


@pytest.mark.usefixtures("own_results")
def test_main_json_with_failing_baseline_emits_evidence_before_ci_exit(
    tmp_path, monkeypatch, capsys
):
    config = tmp_path / "benchmark.json"
    baseline = tmp_path / "baseline.json"
    config.write_text(
        '{"prompt":"Reply with ok.","models":[{"provider":"mock","model":"local"}],"warmups":0,"repetitions":1}'
    )
    baseline.write_text('{"models": []}')
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(config),
            "--baseline",
            str(baseline),
            "--json",
            "--ci",
            "--no-save",
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 1
    assert json.loads(capsys.readouterr().out)["baseline_diff"]["ok"] is False


def test_replay_loads_env_file_beside_the_recorded_source_config(tmp_path, monkeypatch):
    source_config = tmp_path / "project" / "benchmark.json"
    source_config.parent.mkdir()
    source_config.write_text("{}")
    result_path = tmp_path / "results" / "run.json"
    result_path.parent.mkdir()
    result_path.write_text(
        json.dumps(
            {
                "source_config_path": str(source_config),
                "source_config": {"prompt": "Reply with ok.", "models": []},
                "models": [],
                "settings": {},
            }
        )
    )
    loaded = []
    monkeypatch.setattr(
        "llm_preflight.env.load_env_file", lambda path: loaded.append(path)
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--replay", str(result_path), "--dry-run"]
    )

    cli.main()

    assert loaded == [source_config.parent / ".env.production"]


@pytest.mark.parametrize(
    ("source_config", "message"),
    [
        (
            {"prompt": "Reply with ok.", "models": [], "presets": 7},
            "'presets' must be a list of strings",
        ),
        (
            {"prompt": "Reply with ok.", "models": 5},
            "'models' must be a list, got int",
        ),
    ],
    ids=["presets", "models"],
)
def test_replay_rejects_a_source_config_with_a_wrong_typed_field(
    tmp_path, monkeypatch, capsys, source_config, message
):
    result_path = tmp_path / "run.json"
    result_path.write_text(
        json.dumps(
            {
                "source_config": source_config,
                "models": [],
                "settings": {},
            }
        )
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--replay", str(result_path), "--dry-run"]
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert message in capsys.readouterr().err


def test_models_from_cli_rejects_an_unprefixed_non_openai_model_name():
    with pytest.raises(ValueError, match="provider:model"):
        run_command._models_from_cli("claude-3-opus")

    assert run_command._models_from_cli("gpt-5.4-mini") == [
        {"provider": "openai", "model": "gpt-5.4-mini"}
    ]


def test_main_enforces_budget_for_tests_selected_on_command_line(monkeypatch, tmp_path):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"model":"fake"}],"warmups":0,"max_requests":6}'
    )

    def fail_run(*args, **kwargs):
        raise AssertionError("budget failure must prevent benchmark execution")

    monkeypatch.setattr("llm_preflight.runner.run_benchmark", fail_run)
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--tests", "all"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2


def test_main_exits_one_for_profile_validation_failures(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"model":"fake","base_url":"https://api.example.com/v1"}]}'
    )
    result = {
        "models": [
            {
                "summary": {"failed": 0},
                "profiles": [
                    {
                        "name": "classification",
                        "summary": {
                            "failed": 0,
                            "valid_output_rate": 0,
                        },
                    }
                ],
            }
        ]
    }
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark", lambda *args, **kwargs: result
    )
    monkeypatch.setattr(
        "llm_preflight.runner.save_result", lambda *args: tmp_path / "result.json"
    )
    monkeypatch.setattr(
        "llm_preflight.reporting.console_report", lambda *args, **kwargs: "rendered"
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--tests", "all"])

    try:
        cli.main()
    except SystemExit as exc:
        assert exc.code == 1
    else:
        raise AssertionError("expected failed validation exit")

    assert capsys.readouterr().out.strip() == "rendered"


@pytest.mark.usefixtures("own_results")
def test_main_no_save_skips_artifact_writes(monkeypatch, tmp_path, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"model":"fake","base_url":"https://api.example.com/v1"}]}'
    )
    result = {"models": [{"summary": {"failed": 0}}], "decision": {"state": "pass"}}

    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark", lambda *args, **kwargs: result
    )
    monkeypatch.setattr(
        "llm_preflight.runner.save_result",
        lambda *args: (_ for _ in ()).throw(AssertionError("must not save")),
    )
    monkeypatch.setattr(
        "llm_preflight.reporting.console_report", lambda *args, **kwargs: "rendered"
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--no-save"])

    cli.main()

    captured = capsys.readouterr()
    assert captured.out.strip() == "rendered"
    assert "Saved raw result" not in captured.err


def test_main_interrupt_exits_cleanly_without_saving(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"hello","models":[{"model":"fake","base_url":"https://api.example.com/v1"}]}'
    )

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("llm_preflight.runner.run_benchmark", interrupt)
    monkeypatch.setattr(
        "llm_preflight.runner.save_result",
        lambda *args: (_ for _ in ()).throw(AssertionError("must not save")),
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config)])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 130
    assert "Benchmark cancelled; no artifacts saved." in capsys.readouterr().err


def test_cli_process_exit_codes_stop_modes_and_budget_enforcement(tmp_path):
    def run(config: dict, *args: str) -> subprocess.CompletedProcess[str]:
        config_path = tmp_path / f"{len(list(tmp_path.iterdir()))}.json"
        config_path.write_text(json.dumps(config))
        environment = dict(os.environ)
        environment.pop("OPENAI_API_KEY", None)
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "llm_preflight.cli",
                str(config_path),
                "--no-save",
                "--json",
                *args,
            ],
            cwd=Path(__file__).parents[1],
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )

    success = run(
        {
            "prompt": "hello",
            "models": [{"provider": "mock", "model": "local", "response": "ok"}],
            "warmups": 0,
        }
    )
    assert success.returncode == 3
    assert json.loads(success.stdout)["decision"]["state"] == "inconclusive"

    validation_failure = run(
        {
            "prompt": "hello",
            "validation": {"regex": "^ok$"},
            "models": [{"provider": "mock", "model": "local", "response": "no"}],
            "warmups": 0,
        }
    )
    assert validation_failure.returncode == 1

    config_failure = run({"prompt": "hello"})
    assert config_failure.returncode == 2

    test_stop = run(
        {
            "prompt": "hello",
            "validation": {"regex": "^ok$"},
            "models": [
                {"provider": "mock", "model": "first", "response": "no"},
                {"provider": "mock", "model": "second", "response": "ok"},
            ],
            "warmups": 0,
        },
        "--stop-on",
        "test-fail",
    )
    assert test_stop.returncode == 1
    assert len(json.loads(test_stop.stdout)["models"]) == 1

    api_stop = run(
        {
            "prompt": "hello",
            "models": [
                {"provider": "openai", "model": "first"},
                {"provider": "mock", "model": "second", "response": "ok"},
            ],
            "warmups": 0,
        },
        "--stop-on",
        "api-error",
    )
    assert api_stop.returncode == 1
    assert len(json.loads(api_stop.stdout)["models"]) == 1

    budget_failure = run(
        {
            "prompt": "hello",
            "models": [{"provider": "mock", "model": "local", "response": "ok"}],
            "warmups": 0,
            "max_requests": 1,
        }
    )
    assert budget_failure.returncode == 2


def test_contract_check_accepts_per_prompt_fixtures_and_lists_each_once(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompts":[{"name":"routing","prompt":"Route.",'
        '"validation":{"exact":"billing"},'
        '"validation_fixtures":[{"name":"right","response":"billing","expect":"pass"},'
        '{"name":"wrong","response":"technical","expect":"fail"}]}],'
        '"models":[{"provider":"mock","model":"local","response":"billing"}]}'
    )
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark",
        lambda *_args, **_kwargs: pytest.fail("contract check must not benchmark"),
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--contract-check"])

    cli.main()
    output = capsys.readouterr().out

    assert "Contract check: ok" in output
    assert output.count("fixture right") == 1
    assert "- ok: prompt routing fixture right expected pass, got pass" in output

    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--prompt", "routing", "--contract-check"],
    )
    cli.main()
    output = capsys.readouterr().out

    assert "Contract check: ok" in output
    assert output.count("fixture right") == 1


def test_change_plan_recommends_contract_check_for_per_prompt_fixtures(
    monkeypatch, tmp_path
):
    config = {
        "prompts": [
            {
                "name": "routing",
                "prompt": "Route.",
                "validation": {"exact": "billing"},
                "validation_fixtures": [
                    {"name": "right", "response": "billing", "expect": "pass"},
                    {"name": "wrong", "response": "technical", "expect": "fail"},
                ],
            }
        ],
        "models": [{"provider": "mock", "model": "local", "response": "billing"}],
    }

    commands = run_command._change_plan_commands(config, tmp_path / "benchmark.json")

    assert any("--contract-check --json" in command for command in commands)


def test_change_plan_commands_carry_the_environment(monkeypatch, tmp_path, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "Reply with ok",
                "validation": {"exact": "ok"},
                "validation_fixtures": [
                    {"name": "right", "response": "ok", "expect": "pass"},
                    {"name": "wrong", "response": "no", "expect": "fail"},
                ],
                "models": [{"provider": "mock", "model": "local", "response": "ok"}],
                "environments": {
                    "ci": {
                        "validation_fixtures": [
                            {"name": "right", "response": "ok", "expect": "pass"},
                            {"name": "wrong", "response": "ok", "expect": "fail"},
                        ]
                    }
                },
            }
        )
    )
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for git in (["init"], ["add", "benchmark.json"], [*identity, "commit", "-m", "x"]):
        subprocess.run(["git", *git], cwd=tmp_path, check=True, capture_output=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(config),
            "--change-plan",
            "HEAD",
            "--env",
            "ci",
            "--json",
        ],
    )
    cli.main()
    commands = json.loads(capsys.readouterr().out)["recommended_commands"]

    assert [command.split(" --env ci")[0].split()[-1] for command in commands] == [
        "--doctor",
        "--contract-check",
        "--dry-run",
    ]
    assert all(" --env ci --json" in command for command in commands)
    monkeypatch.setattr(sys, "argv", shlex.split(commands[1]))
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 1


@pytest.mark.parametrize("names", [["-short"], ["-short", "second"]])
def test_change_plan_commands_accept_names_starting_with_a_hyphen(
    names, monkeypatch, tmp_path, capsys
):
    path = tmp_path / "benchmark.json"
    path.write_text(
        json.dumps(
            {
                "prompts": [{"name": name, "prompt": "Reply OK."} for name in names],
                "environments": {"-e": {"repetitions": 2}},
                "models": [{"provider": "openai", "model": "gpt-5.6-luna"}],
            }
        ),
        encoding="utf-8",
    )
    config = json.loads(path.read_text(encoding="utf-8"))
    command = shlex.split(run_command._change_plan_commands(config, path, "-e")[-1])
    monkeypatch.setattr(sys, "argv", command[command.index(str(path)) - 1 :])

    cli.main()

    assert json.loads(capsys.readouterr().out)["requests"] > 0


def test_selecting_a_bundled_custom_prompt_runs_it_without_unknown_profiles():
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "llm_preflight",
            "examples/custom-contracts/content-rule.json",
            "--prompt",
            "content-rule",
            "--no-save",
            "--json",
        ],
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 3, completed.stderr


def test_contract_check_prints_a_note_for_a_prompt_without_fixtures(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "name": "mix",
                "repetitions": 1,
                "warmups": 0,
                "models": [
                    {
                        "name": "m",
                        "provider": "mock",
                        "model": "local",
                        "response": "alpha",
                    }
                ],
                "prompt": "say alpha",
                "validation": {"contains": "alpha"},
                "validation_fixtures": [
                    {"name": "top-pass", "response": "alpha", "expect": "pass"},
                    {"name": "top-fail", "response": "beta", "expect": "fail"},
                ],
                "prompts": [
                    {
                        "name": "p1",
                        "prompt": "say beta",
                        "validation": {"contains": "beta"},
                        "validation_fixtures": [
                            {"name": "p1-pass", "response": "beta", "expect": "pass"},
                            {"name": "p1-fail", "response": "alpha", "expect": "fail"},
                        ],
                    },
                    {
                        "name": "p2",
                        "prompt": "say gamma",
                        "validation": {"regex": "^gamma$"},
                    },
                    {"name": "p3", "prompt": "say delta"},
                ],
            }
        )
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--contract-check"])

    cli.main()
    output = capsys.readouterr().out

    assert "- note: prompt p2 declares no fixtures" in output
    assert "prompt p3" not in output


from datetime import date as _date

from llm_preflight import retirements as _retirements

_RETIREMENT_URL = "https://example.test/deprecations"
_RETIREMENT_TABLE = {
    ("openai", "gpt-gone"): {
        "status": "deprecated",
        "retirement_date": "2026-10-01",
        "replacement": "gpt-new",
        "as_of": "2026-10-01",
        "source_url": _RETIREMENT_URL,
    },
    ("openai", "gpt-going"): {
        "status": "deprecated",
        "retirement_date": "2027-04-01",
        "as_of": "2026-10-01",
        "source_url": _RETIREMENT_URL,
    },
    ("openai", "gpt-new"): {
        "status": "active",
        "as_of": "2026-10-01",
        "source_url": _RETIREMENT_URL,
    },
    ("openai", "gpt-old-row"): {
        "status": "deprecated",
        "retirement_date": "2027-01-01",
        "replacement": "gpt-new",
        "as_of": "2026-01-01",
        "source_url": _RETIREMENT_URL,
    },
}


@pytest.fixture
def retirement_table(monkeypatch):
    monkeypatch.setattr(_retirements, "PUBLIC_RETIREMENTS", _RETIREMENT_TABLE)

    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 9))


def _audit_text(monkeypatch, capsys, tmp_path, *flags):
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), *flags]
    )
    cli.main()
    return _without_data_age(capsys.readouterr().out.splitlines())


def _without_data_age(lines):
    """The data age ends the first line; `test_ci_blocks` checks it."""
    return [lines[0].split(" Oldest bundled row ")[0], *lines[1:]]


def test_scan_text_shows_the_expiry_notice_without_changing_the_exit(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 25))
    (tmp_path / "app.py").write_text('a = "gpt-new"\n')
    lines = _audit_text(monkeypatch, capsys, tmp_path)
    assert any("valid until 2026-10-31" in line for line in lines)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 20))
    lines = _audit_text(monkeypatch, capsys, tmp_path)
    assert not any("valid until" in line for line in lines)


def test_audit_source_leads_with_the_verdict_and_groups_findings_by_model(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / "app.py").write_text('a = "gpt-going"\nb = "gpt-gone"\n')
    (tmp_path / "other.py").write_text('c = "gpt-gone"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines == [
        (
            "Decision: fail — 2 files audited; 3 model references: 2 retired, "
            "1 retiring or stale, 0 unknown."
        ),
        "Exit 0 — add --ci to exit 1 on this decision.",
        (
            "Files: every file under the path; .gitignore is not applied because "
            "git is not installed."
        ),
        "Coverage: 3 model references found, 0 unknown, 0 runtime-built, 0 skipped.",
        "Retired:",
        "  gpt-gone (2 references) — retired 2026-10-01, replacement gpt-new",
        "    app.py:2",
        "    other.py:1",
        (
            '    Next: llm-preflight --quick "<your prompt>" '
            "--models openai:gpt-gone,openai:gpt-new --dry-run"
        ),
        "Retiring or stale:",
        (
            "  gpt-going (1 reference) — retiring 2027-04-01, no single replacement "
            "recorded"
        ),
        "    app.py:1",
        (
            "    Next: no single replacement recorded; read the page, choose one and "
            f"preflight it ({_RETIREMENT_URL})"
        ),
    ]


def test_audit_source_exit_is_zero_without_ci(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "app.py").write_text('a = "gpt-gone"\n')
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path)])
    cli.main()  # no SystemExit


@pytest.mark.parametrize(
    ("source", "without_ci", "code", "with_ci"),
    [
        (
            'a = "gpt-gone"\n',
            "Exit 0 — add --ci to exit 1 on this decision.",
            1,
            "Exit 1 (--ci): a referenced model is retired.",
        ),
        (
            'a = "gpt-going"\n',
            "Exit 0 — add --ci to exit 3 on this decision.",
            3,
            (
                "Exit 3 (--ci): a referenced model is retiring or its snapshot row "
                "is stale."
            ),
        ),
        (
            'a = "gpt-new"\n',
            "Exit 0 — --ci also exits 0 on this decision.",
            0,
            "Exit 0 (--ci): no referenced model has a retirement finding in the snapshot.",
        ),
    ],
)
def test_audit_source_second_line_states_the_exit_semantics(
    monkeypatch, tmp_path, capsys, retirement_table, source, without_ci, code, with_ci
):
    (tmp_path / "app.py").write_text(source)

    assert _audit_text(monkeypatch, capsys, tmp_path)[1] == without_ci

    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )
    if code:
        with pytest.raises(SystemExit) as exc_info:
            cli.main()
        assert exc_info.value.code == code
    else:
        cli.main()
    assert capsys.readouterr().out.splitlines()[1] == with_ci


def _many_retired_models(monkeypatch, tmp_path, count, locations):
    table = {
        ("openai", f"gpt-r{index:02d}"): {
            "status": "deprecated",
            "retirement_date": "2026-10-01",
            "as_of": "2026-10-01",
            "source_url": _RETIREMENT_URL,
        }
        for index in range(count)
    }
    table[("openai", "gpt-going")] = _RETIREMENT_TABLE[("openai", "gpt-going")]
    monkeypatch.setattr(_retirements, "PUBLIC_RETIREMENTS", table)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 9))
    source = [f'a = "gpt-r{index:02d}"' for index in range(count)]
    source += ['b = "gpt-r00"'] * (locations - 1)
    source.append('c = "gpt-going"')
    (tmp_path / "app.py").write_text("\n".join(source) + "\n")


def test_audit_source_caps_model_groups_and_locations_by_default(
    monkeypatch, tmp_path, capsys
):
    models = reporting._AUDIT_MODEL_LIMIT + 2
    locations = reporting._AUDIT_LOCATION_LIMIT + 4
    _many_retired_models(monkeypatch, tmp_path, models, locations)

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    groups = [line for line in lines if line.startswith("  gpt-")]
    assert len(groups) == reporting._AUDIT_MODEL_LIMIT
    assert groups[0] == (
        f"  gpt-r00 ({locations} references) — retired 2026-10-01, no single "
        "replacement recorded"
    )
    assert "Retiring or stale:" not in lines
    assert "    4 more locations — use --all" in lines
    assert lines[-1] == "3 more models (2 retired, 1 retiring or stale) — use --all"
    first_group = lines[lines.index(groups[0]) + 1 :]
    assert first_group[: reporting._AUDIT_LOCATION_LIMIT + 1] == [
        *(f"    app.py:{line}" for line in (1, models + 1, models + 2)),
        "    4 more locations — use --all",
    ]


def test_audit_source_all_prints_every_group_and_location(
    monkeypatch, tmp_path, capsys
):
    models = reporting._AUDIT_MODEL_LIMIT + 2
    locations = reporting._AUDIT_LOCATION_LIMIT + 4
    _many_retired_models(monkeypatch, tmp_path, models, locations)

    lines = _audit_text(monkeypatch, capsys, tmp_path, "--all")

    assert len([line for line in lines if line.startswith("  gpt-")]) == models + 1
    assert len([line for line in lines if line.startswith("    app.py:")]) == (
        models + locations
    )
    assert not [line for line in lines if "use --all" in line]
    assert lines.index("Retired:") < lines.index("Retiring or stale:")


def test_audit_source_collapses_references_without_a_retirement_finding(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "app.py").write_text(
        'a = "gpt-mystery"\nb = "gpt-mystery"\nc = "gpt-other"\nd = "gpt-gone"\n'
    )

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[-1] == (
        "Unknown (no data): 3 references, 3 also without a bundled price "
        "— use --all to list them."
    )
    assert not [line for line in lines if "gpt-mystery" in line]

    lines = _audit_text(monkeypatch, capsys, tmp_path, "--all")

    head = "Unknown (no data): 3 references, 3 also without a bundled price:"
    unknown = lines[lines.index(head) :]
    assert unknown == [
        head,
        "  name not shown (3 references)",
        "    app.py:1",
        "    app.py:2",
        "    app.py:3",
    ]


def test_audit_source_all_requires_audit_source(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--all"])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 2
    assert "--all requires --audit-source" in capsys.readouterr().err


def test_audit_source_json_keeps_its_contract_and_is_never_capped(
    monkeypatch, tmp_path, capsys
):
    models = reporting._AUDIT_MODEL_LIMIT + 2
    _many_retired_models(
        monkeypatch, tmp_path, models, reporting._AUDIT_LOCATION_LIMIT + 4
    )
    monkeypatch.setattr(shutil, "which", lambda name: None)

    payloads = []
    for flags in ([], ["--all"]):
        monkeypatch.setattr(
            sys,
            "argv",
            ["llm-preflight", "--audit-source", str(tmp_path), "--json", *flags],
        )
        cli.main()
        payloads.append(json.loads(capsys.readouterr().out))

    assert payloads[0] == payloads[1]
    report = payloads[0]
    assert set(report) == {
        "root",
        "network_accessed",
        "files_scanned",
        "file_selection",
        "file_selection_reason",
        "files_unreadable",
        "references",
        "coverage",
        "unresolved",
        "findings",
        "ok",
        "decision",
        "next_commands",
        "retirement_snapshot",
        "confidence",
        "notes",
        "models_data",
        "call_sites",
        "call_summary",
    }
    assert report["file_selection"] == "filesystem"
    assert len(report["references"]) == models + reporting._AUDIT_LOCATION_LIMIT + 4
    assert report["findings"] == report["references"]
    assert report["decision"] == "fail"


@pytest.mark.parametrize(
    ("source", "code"),
    [('a = "gpt-gone"\n', 1), ('a = "gpt-going"\n', 3)],
)
def test_audit_source_ci_exits_on_the_verdict(
    monkeypatch, tmp_path, capsys, retirement_table, source, code
):
    (tmp_path / "app.py").write_text(source)
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "--audit-source", str(tmp_path), "--ci", "--json"],
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == code
    assert json.loads(capsys.readouterr().out)["decision"] in {"fail", "inconclusive"}


@pytest.mark.parametrize(
    "reference",
    [
        "gpt-daybreak-blue-latest",
        "gpt-daybreak-red-latest",
        "openai/gpt-daybreak-red-latest",
    ],
)
def test_audit_source_ci_reports_the_daybreak_latest_aliases(
    monkeypatch, tmp_path, capsys, reference
):
    (tmp_path / "app.py").write_text(f'model = "{reference}"\n')
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "--audit-source", str(tmp_path), "--ci", "--json"],
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 3
    report = json.loads(capsys.readouterr().out)
    assert report["decision"] == "inconclusive"
    assert reference.removeprefix("openai/") in json.dumps(report)


def test_audit_source_ci_passes_on_unknown_ids(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "app.py").write_text('a = "gpt-5.4-mini"\n')
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )
    cli.main()
    assert "Decision: none" in capsys.readouterr().out


def test_audit_source_reports_none_when_no_reference_is_in_the_snapshot(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "app.py").write_text('a = "gpt-5.4-mini"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[0] == (
        "Decision: none (1 of 1 model reference has no snapshot row) — "
        "1 file audited; 1 model reference: 0 retired, 0 retiring or stale, "
        "1 unknown."
    )
    assert lines[1] == "Exit 0 — --ci also exits 0 on this decision."
    assert len(lines) == 5


def _doctor_config(tmp_path, model):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps({"prompt": "hi", "models": [{"provider": "openai", "model": model}]})
    )
    return config


def test_doctor_prints_a_retirement_warning_and_exits_zero(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = _doctor_config(tmp_path, "gpt-going")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--doctor", "--no-env-file"]
    )
    cli.main()
    out = capsys.readouterr().out
    assert "Doctor: ok" in out
    assert "- warning: gpt-going: retirement announced for 2027-04-01" in out
    assert "Next:" in out
    assert f"  gpt-going: no single replacement recorded; see {_RETIREMENT_URL}" in out


def test_doctor_ci_exits_three_on_a_retiring_model(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = _doctor_config(tmp_path, "gpt-going")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--doctor", "--ci", "--no-env-file"]
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 3


def test_doctor_prints_a_stale_row_warning_and_ci_exits_three(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = _doctor_config(tmp_path, "gpt-old-row")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--doctor", "--no-env-file"]
    )
    cli.main()
    out = capsys.readouterr().out
    assert "Doctor: ok" in out
    assert (
        "- warning: gpt-old-row: retirement announced for 2027-01-01; snapshot row "
        "reviewed 2026-01-01 is older than 30 days" in out
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--doctor", "--ci", "--no-env-file"]
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 3


def test_audit_source_that_reads_no_file_says_so_and_ci_is_inconclusive(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / "README.md").write_text('model = "gpt-gone"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines == [
        (
            "Decision: inconclusive — nothing was audited: the path holds no "
            "source file outside skipped directories."
        ),
        "Exit 0 — add --ci to exit 3 on this decision.",
        (
            "Files: every file under the path; .gitignore is not applied because "
            "git is not installed."
        ),
    ]
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 3
    assert capsys.readouterr().out.splitlines()[1] == (
        "Exit 3 (--ci): no file was audited, so nothing is verified."
    )


def test_audit_source_that_could_read_no_file_says_so_and_ci_is_inconclusive(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / "models.json").write_text('{"model": "gpt-gone"}\n', encoding="utf-16")

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[0] == (
        "Decision: inconclusive — nothing was audited: no selected file "
        "is readable UTF-8 text within the size limit."
    )
    assert (
        lines[-1]
        == "Not audited: 1 file or folder that could not be opened or read as UTF-8 text, or over the size limit."
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 3


def test_audit_source_mentions_unreadable_files_after_the_file_selection(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / "app.py").write_text('a = "gpt-new"\n')
    (tmp_path / "a.json").write_text("{}", encoding="utf-16")
    (tmp_path / "b.json").write_text("{}", encoding="utf-16")

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[0].startswith("Decision: inconclusive — 1 file audited; ")
    assert (
        lines[3]
        == "Not audited: 2 files or folders that could not be opened or read as UTF-8 text, or over the size limit."
    )


def test_audit_source_prints_a_name_that_is_not_utf8_as_utf8_text(
    monkeypatch, tmp_path, capsys, retirement_table, non_utf8_file_names
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / os.fsdecode(b"bad\xff.py")).write_text('a = "gpt-gone"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)
    report = json.loads("\n".join(_audit_text(monkeypatch, capsys, tmp_path, "--json")))

    assert "    bad\\xff.py:1" in lines
    assert report["references"][0]["path"] == "bad\\xff.py"
    # A lone surrogate cannot be encoded, so these fail on any escaped byte.
    "\n".join(lines).encode("utf-8")
    json.dumps(report, ensure_ascii=False).encode("utf-8")


def test_audit_source_names_the_unlisted_files_when_git_lists_none(
    monkeypatch, tmp_path, capsys
):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "README.md").write_text("notes\n")

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[0] == (
        "Decision: inconclusive — nothing was audited: git lists no tracked or "
        "unignored source file under the path."
    )


def test_audit_source_prints_a_retired_model_without_a_recorded_date(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(
        _retirements,
        "PUBLIC_RETIREMENTS",
        {
            ("openai", "gpt-undated"): {
                "status": "retired",
                "as_of": "2026-10-01",
                "source_url": _RETIREMENT_URL,
            }
        },
    )
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 9))
    (tmp_path / "app.py").write_text('a = "gpt-undated"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[lines.index("Retired:") + 1] == (
        "  gpt-undated (1 reference) — retired (date not recorded), no single "
        "replacement recorded"
    )


def test_audit_source_prints_a_retiring_model_without_a_recorded_date(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(
        _retirements,
        "PUBLIC_RETIREMENTS",
        {
            ("openai", "gpt-undated"): {
                "status": "deprecated",
                "as_of": "2026-10-01",
                "source_url": _RETIREMENT_URL,
            }
        },
    )
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 9))
    (tmp_path / "app.py").write_text('a = "gpt-undated"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert any(
        "retiring (date not recorded)" in line and "to be announced" not in line
        for line in lines
    )


def test_audit_source_terminal_output_shows_a_stale_reference(
    monkeypatch, tmp_path, capsys, retirement_table
):
    row = _RETIREMENT_TABLE[("openai", "gpt-old-row")]
    monkeypatch.setitem(
        _RETIREMENT_TABLE,
        ("openai", "gpt-old-row"),
        {**row, "status": "active", "retirement_date": None},
    )
    (tmp_path / "app.py").write_text('a = "gpt-old-row"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[0].startswith("Decision: inconclusive — ")
    assert lines[0].endswith(": 0 retired, 1 retiring or stale, 0 unknown.")
    assert lines[4:] == [
        "Retiring or stale:",
        (
            "  gpt-old-row (1 reference) — snapshot stale (snapshot row reviewed "
            "2026-01-01 is older than 30 days)"
        ),
        "    app.py:1",
        (
            '    Next: llm-preflight --quick "<your prompt>" '
            "--models openai:gpt-old-row,openai:gpt-new --dry-run"
        ),
    ]


def test_doctor_exits_one_on_a_retired_model_with_or_without_ci(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = _doctor_config(tmp_path, "gpt-gone")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--doctor", "--no-env-file"]
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "- fail: gpt-gone: retired on 2026-10-01" in out
    assert "Next:" in out
    assert (
        '  llm-preflight --quick "<your prompt>" '
        "--models openai:gpt-gone,openai:gpt-new --dry-run" in out
    )


def _dry_run_config(tmp_path, *models):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "repetitions": 1,
                "warmups": 0,
                "models": [{"provider": "openai", "model": m} for m in models],
            }
        )
    )
    return config


def test_dry_run_plan_breaks_down_the_profiles_the_config_selects():
    config = {
        "prompt": "hi",
        "models": [{"provider": "openai", "model": "gpt-5.4-mini"}],
        "profiles": "support-classification,strict-json-extraction",
    }
    selected = planning.dry_run_plan(
        {k: v for k, v in config.items() if k != "profiles"},
        "support-classification,strict-json-extraction",
    )

    plan = planning.dry_run_plan(config)

    assert (
        plan["tests"]
        == selected["tests"]
        == ["strict-json-extraction", "support-classification"]
    )
    assert plan["test_breakdown"] == selected["test_breakdown"]
    assert plan["requests"] == selected["requests"]
    assert [item["name"] for item in plan["test_breakdown"]] == plan["tests"]


def test_dry_run_omits_a_next_command_whose_replacement_is_already_selected(
    monkeypatch, tmp_path, capsys, retirement_table
):
    config = _dry_run_config(tmp_path, "gpt-gone", "gpt-new")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--no-env-file"]
    )
    cli.main()
    out = capsys.readouterr().out
    assert (
        "- openai/gpt-gone: retired 2026-10-01 — provider names gpt-new as the "
        "replacement; it is already in this plan (" in out
    )
    assert "preview it with the next command" not in out
    assert "Next:" not in out


def test_dry_run_json_omits_a_next_command_whose_replacement_is_already_selected(
    monkeypatch, tmp_path, capsys, retirement_table
):
    config = _dry_run_config(tmp_path, "gpt-gone", "gpt-new", "gpt-old-row")
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--dry-run", "--json", "--no-env-file"],
    )
    cli.main()
    retirements = json.loads(capsys.readouterr().out)["retirements"]
    gone = retirements["models"][0]
    assert gone["model"] == "gpt-gone"
    assert gone["next_step"].startswith(
        "provider names gpt-new as the replacement; it is already in this plan ("
    )
    assert "next_command" not in gone
    assert retirements["next_commands"] == []


def test_dry_run_text_prints_the_next_commands_the_plan_carries():
    command = (
        'llm-preflight --quick "<your prompt>" --models openai:a,openai:b --dry-run'
    )
    entry = {
        "provider": "openai",
        "model": "a",
        "status": "retired",
        "retirement_date": "2026-10-01",
        "replacement": "b",
        "source_url": _RETIREMENT_URL,
        "next_step": "provider names b as the replacement",
        "next_command": command,
    }
    plan = {
        "benchmark": "plan",
        "models": [{"provider": "openai", "model": "a"}],
        "tests": ["config prompt"],
        "requests": 1,
        "possible_requests": 1,
        "retry_max_attempts": 1,
        "estimated_cost_usd": None,
        "maximum_estimated_cost_usd": None,
        "pricing_warnings": [],
        "configuration_warnings": [],
        "save_responses": False,
        "stop_on": "none",
        "retirements": {
            "summary": {"retired": 1},
            "models": [entry],
            "next_commands": [],
        },
    }

    assert "Next:" not in reporting.format_dry_run_plan(plan)
    plan["retirements"]["next_commands"] = [command]
    assert f"Next:\n  {command}" in reporting.format_dry_run_plan(plan)


def test_dry_run_json_carries_the_retirement_report(
    monkeypatch, tmp_path, capsys, retirement_table
):
    config = _dry_run_config(tmp_path, "gpt-going")
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--dry-run", "--json", "--no-env-file"],
    )
    cli.main()
    plan = json.loads(capsys.readouterr().out)
    assert plan["retirements"]["decision"] == "inconclusive"
    assert plan["retirements"]["models"][0]["status"] == "retiring"


@pytest.mark.parametrize(("model", "code"), [("gpt-gone", 1), ("gpt-going", 3)])
def test_dry_run_ci_exits_on_the_retirement_verdict(
    monkeypatch, tmp_path, capsys, retirement_table, model, code
):
    config = _dry_run_config(tmp_path, model)
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--dry-run", "--ci", "--no-env-file"],
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == code


def test_dry_run_without_ci_exits_zero_on_a_retired_model(
    monkeypatch, tmp_path, capsys, retirement_table
):
    config = _dry_run_config(tmp_path, "gpt-gone")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--no-env-file"]
    )
    cli.main()


def test_expiry_notice_does_not_change_decision_or_exit(
    monkeypatch, tmp_path, capsys, retirement_table
):
    # The selected row was reviewed 2026-10-01, so its window ends 2026-10-31.
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 25))
    config = _dry_run_config(tmp_path, "gpt-new")
    argv = ["llm-preflight", str(config), "--dry-run", "--no-env-file"]
    monkeypatch.setattr(sys, "argv", [*argv, "--ci"])
    cli.main()
    assert "valid until 2026-10-31" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", [*argv, "--json"])
    cli.main()
    plan = json.loads(capsys.readouterr().out)
    assert plan["retirements"]["snapshot"]["valid_until"] == "2026-10-31"
    assert plan["retirements"]["decision"] == "pass"
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 20))
    monkeypatch.setattr(sys, "argv", argv)
    cli.main()
    assert "valid until" not in capsys.readouterr().out


def test_expiry_notice_is_skipped_when_no_selected_model_has_a_row(
    monkeypatch, tmp_path, capsys, retirement_table
):
    # The table's oldest row ends 2026-01-31; that bundled-wide date must not show.
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 1, 25))
    (tmp_path / "app.py").write_text('a = "gpt-5.4-mini"\n')
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert not any(
        "valid until" in x for x in _audit_text(monkeypatch, capsys, tmp_path)
    )
    config = _dry_run_config(tmp_path, "gpt-5.4-mini")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--no-env-file"]
    )
    cli.main()
    assert "valid until" not in capsys.readouterr().out


def test_doctor_text_shows_the_expiry_notice(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 25))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = _dry_run_config(tmp_path, "gpt-new")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--doctor", "--no-env-file"]
    )
    cli.main()
    assert "valid until 2026-10-31" in capsys.readouterr().out


def test_dry_run_prints_no_retirement_block_when_all_unknown(
    monkeypatch, tmp_path, capsys, retirement_table
):
    config = _dry_run_config(tmp_path, "gpt-5.4-mini")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--no-env-file"]
    )
    cli.main()
    assert "Retirements:" not in capsys.readouterr().out


def test_dry_run_keeps_direct_replacement_command_for_providerless_proxy(
    retirement_table,
):
    config = {
        "prompt": "hi",
        "repetitions": 1,
        "warmups": 0,
        "models": [
            {"provider": "openai", "model": "gpt-gone"},
            {"model": "gpt-new", "base_url": "https://proxy.example/v1"},
        ],
    }

    plan = planning.dry_run_plan(config, today=_date(2026, 10, 9))

    retired = plan["retirements"]["models"][0]
    command = (
        'llm-preflight --quick "<your prompt>" '
        "--models openai:gpt-gone,openai:gpt-new --dry-run"
    )
    assert retired["next_command"] == command
    assert plan["retirements"]["next_commands"] == [command]
    assert "already in this plan" not in retired["next_step"]
    assert command in reporting.format_dry_run_plan(plan)


def test_dry_run_plan_keys_unchanged():
    plan = planning.dry_run_plan(
        {"prompt": "hi", "models": [{"provider": "mock", "model": "local"}]}
    )
    assert set(plan) == {
        "benchmark", "models", "tests", "test_breakdown", "requests",
        "possible_requests", "retry_max_attempts", "estimated_cost_usd",
        "maximum_estimated_cost_usd", "budget_limits", "pricing_warnings",
        "pricing_coverage", "retirements", "configuration_warnings", "presets",
        "request", "save_responses", "stop_on",
    }  # fmt: skip


def _unreadable_change_plan_repository(tmp_path, name):
    def git(*args):
        subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, text=True, capture_output=True
        )

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test User")
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"Reply with ok","validation":{"exact":"ok"},'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )
    git("add", "benchmark.json")
    git("commit", "-m", "initial")
    (tmp_path / name).write_bytes(b"\xff\xfe\x00")
    return config


def test_change_plan_text_and_json_agree_on_an_unreadable_file(
    monkeypatch, tmp_path, capsys
):
    config = _unreadable_change_plan_repository(tmp_path, "blob.py")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--change-plan", "HEAD", "--json"]
    )
    cli.main()
    plan = json.loads(capsys.readouterr().out)["change_plan"]
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--change-plan", "HEAD"]
    )
    cli.main()
    text = capsys.readouterr().out

    assert plan["files_unreadable"] == 1
    assert plan["unreadable_files"] == ["blob.py"]
    assert plan["plan_incomplete"] is True
    assert plan["notes"][0] in text
    assert "    blob.py" in text.splitlines()


def test_change_plan_text_escapes_an_unreadable_name(monkeypatch, tmp_path, capsys):
    config = _unreadable_change_plan_repository(tmp_path, "bad\nname.py")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--change-plan", "HEAD"]
    )

    cli.main()

    lines = capsys.readouterr().out.splitlines()
    assert "    bad\\nname.py" in lines
    assert "name.bin" not in lines


_URL_PARTS = (
    "https://proxy.example:8443/SENTINELPATH/v1;SENTINELPARAM=1"
    "?key=SENTINELQUERY#SENTINELFRAG"
)
_SENTINELS = ("SENTINELPATH", "SENTINELPARAM", "SENTINELQUERY")
_MASKED_URL = "https://proxy.example:8443/[REDACTED]"


def _token_url_config(tmp_path):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "ok",
                "models": [
                    {
                        "provider": "openai_compatible",
                        "model": "router",
                        "base_url": _URL_PARTS,
                    }
                ],
            }
        )
    )
    return config


def _run_cli(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    cli.main()
    return capsys.readouterr().out


def test_dry_run_json_never_prints_a_url_token(monkeypatch, tmp_path, capsys):
    config = _token_url_config(tmp_path)

    out = _run_cli(
        monkeypatch, capsys, str(config), "--dry-run", "--json", "--no-env-file"
    )

    assert not [word for word in _SENTINELS if word in out]
    assert json.loads(out)["models"][0]["base_url"] == _MASKED_URL


def test_dry_run_receipt_and_verify_output_mask_base_url(monkeypatch, tmp_path, capsys):
    config = _token_url_config(tmp_path)
    receipt = tmp_path / "approval.json"

    written = _run_cli(
        monkeypatch,
        capsys,
        str(config),
        "--dry-run",
        "--no-env-file",
        "--approval-receipt",
        str(receipt),
        "--approval-note",
        "Reviewed.",
        "--approval-expires-at",
        "2099-01-01T00:00:00+00:00",
        "--json",
    )
    verified = _run_cli(
        monkeypatch,
        capsys,
        str(config),
        "--dry-run",
        "--no-env-file",
        "--verify-approval-receipt",
        str(receipt),
        "--json",
    )

    for out in (written, verified):
        assert not [word for word in _SENTINELS if word in out]
        assert json.loads(out)["plan"]["models"][0]["base_url"] == _MASKED_URL
    assert json.loads(verified)["approval_verification"]["state"] == "recorded"


_MOCK_MODELS = [{"provider": "mock", "model": "local", "response": "ok"}]
_ISSUE_SHAPES = {
    "list": ([], "config must be a JSON object"),
    "profiles-object": (
        {"prompt": "hi", "models": _MOCK_MODELS, "profiles": [{"a": 1}]},
        "'profiles'",
    ),
    "presets-int": (
        {"prompt": "hi", "models": _MOCK_MODELS, "presets": 5},
        "'presets'",
    ),
    "models-int": ({"prompt": "hi", "models": 5}, "'models'"),
    "prompt-int": ({"prompt": 5, "models": _MOCK_MODELS}, "'prompt'"),
}


@pytest.mark.parametrize("flag", ["--dry-run", "--doctor"])
@pytest.mark.parametrize("shape", sorted(_ISSUE_SHAPES))
def test_malformed_config_shape_is_a_config_error(
    monkeypatch, tmp_path, capsys, shape, flag
):
    config_data, field = _ISSUE_SHAPES[shape]
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps(config_data))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), flag])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    err = capsys.readouterr().err
    assert exc.value.code == 2
    assert field in err
    assert "Traceback" not in err


@pytest.mark.parametrize("flag", ["--dry-run", "--doctor"])
@pytest.mark.parametrize(
    "config_data",
    [
        "text",
        None,
        5,
        {"prompt": "hi", "models": _MOCK_MODELS, "profiles": 5},
        {"prompt": "hi", "models": _MOCK_MODELS, "profiles": {"a": 1}},
        {"prompt": "hi", "models": _MOCK_MODELS, "presets": None},
        {"prompt": "hi", "models": _MOCK_MODELS, "presets": [5]},
        {"prompt": "hi", "models": []},
        {"prompt": "hi", "models": "x"},
        {"prompts": 5, "models": _MOCK_MODELS},
        {"prompt": "hi", "models": _MOCK_MODELS, "environments": 5},
        {"prompt": "hi", "models": _MOCK_MODELS, "validation": 5},
    ],
)
def test_malformed_config_probe_shapes_never_traceback(
    monkeypatch, tmp_path, capsys, config_data, flag
):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps(config_data))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), flag])

    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code or 0

    assert code in {0, 2}
    assert "Traceback" not in capsys.readouterr().err


def test_environment_overlay_with_malformed_presets_is_a_config_error(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": _MOCK_MODELS,
                "environments": {"ci": {"presets": 5}},
            }
        )
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--env", "ci"]
    )

    with pytest.raises(SystemExit) as exc:
        cli.main()

    err = capsys.readouterr().err
    assert exc.value.code == 2
    assert "'environments.ci.presets' must be a list of strings" in err


@pytest.mark.parametrize(
    "overlay", [{"models": 5}, {"prompt": 5}], ids=["models", "prompt"]
)
def test_environment_overlay_with_numeric_models_or_prompt_is_a_config_error(
    monkeypatch, tmp_path, capsys, overlay
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": _MOCK_MODELS,
                "environments": {"ci": overlay},
            }
        )
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--env", "ci"]
    )

    with pytest.raises(SystemExit) as exc:
        cli.main()

    err = capsys.readouterr().err
    assert exc.value.code == 2
    assert f"'environments.ci.{next(iter(overlay))}' must be" in err
    assert "Traceback" not in err


def _exit_code(monkeypatch, capsys, argv):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    else:
        code = 0
    assert "Traceback" not in capsys.readouterr().err
    return code


def test_numeric_prompt_real_run_is_a_config_error(monkeypatch, tmp_path, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps({"prompt": 5, "models": _MOCK_MODELS}))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--no-save"])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    err = capsys.readouterr().err
    assert exc.value.code == 2
    assert "'prompt'" in err
    assert "Traceback" not in err


def test_numeric_prompt_with_selected_tests_is_a_config_error(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps({"prompt": 5, "models": _MOCK_MODELS}))

    code = _exit_code(
        monkeypatch,
        capsys,
        [str(config), "--tests", "structured-output-check", "--dry-run"],
    )

    assert code == 2


@pytest.mark.parametrize("extra", [{"prompt": "hi"}, {"prompt": ""}], ids=str)
def test_string_and_empty_prompt_still_dry_run(monkeypatch, tmp_path, capsys, extra):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps({"models": _MOCK_MODELS, **extra}))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--dry-run"])

    cli.main()

    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize("flags", [["--dry-run"], []])
@pytest.mark.parametrize("presets", [5, True])
def test_prompt_selected_with_numeric_presets_is_a_config_error(
    monkeypatch, tmp_path, capsys, presets, flags
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "models": _MOCK_MODELS,
                "prompts": [{"name": "a", "prompt": "x", "presets": presets}],
            }
        )
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--prompt", "a", *flags]
    )

    with pytest.raises(SystemExit) as exc:
        cli.main()

    err = capsys.readouterr().err
    assert exc.value.code == 2
    assert "'prompts[0].presets' must be" in err
    assert "Traceback" not in err


def _capped_config(tmp_path, **extra):
    config = tmp_path / "capped.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "repetitions": 3,
                "warmups": 0,
                "max_requests": 1,
                "models": [{"provider": "mock", "model": "m", "response": "ok"}],
                **extra,
            }
        )
    )
    return config


def _cap_cli(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    captured = capsys.readouterr()
    return exc_info.value.code, captured.out, captured.err


def test_dry_run_request_cap_breach_exits_like_live_run(monkeypatch, tmp_path, capsys):
    config = _capped_config(tmp_path)
    live = _cap_cli(
        monkeypatch, capsys, str(config), "--no-env-file", "--output-dir", str(tmp_path)
    )
    dry = _cap_cli(monkeypatch, capsys, str(config), "--dry-run", "--no-env-file")
    assert live[0] == dry[0] == 2
    assert "possible requests 6 exceed max_requests 1" in live[2]
    assert dry[2] == live[2]
    assert "Requests: 3 nominal; up to 6 with 2 attempts" in dry[1]


def test_dry_run_json_and_text_show_budget_limits(monkeypatch, tmp_path, capsys):
    within = _capped_config(
        tmp_path,
        max_requests=6,
        max_estimated_cost_usd=0.5,
        models=[
            {
                "provider": "mock",
                "model": "m",
                "response": "ok",
                "input_cost_per_million": 1,
                "output_cost_per_million": 1,
            }
        ],
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(within), "--dry-run", "--no-env-file"]
    )
    cli.main()
    text = capsys.readouterr().out
    assert "Limits: max_requests 6; max_estimated_cost_usd $0.500000" in text
    assert "Limit breach" not in text
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(within), "--dry-run", "--json", "--no-env-file"],
    )
    cli.main()
    assert json.loads(capsys.readouterr().out)["budget_limits"] == {
        "max_requests": 6,
        "max_estimated_cost_usd": 0.5,
        "violations": [],
    }
    code, out, _err = _cap_cli(
        monkeypatch,
        capsys,
        str(_capped_config(tmp_path)),
        "--dry-run",
        "--json",
        "--no-env-file",
    )
    assert code == 2
    assert json.loads(out)["budget_limits"]["violations"] == [
        "possible requests 6 exceed max_requests 1"
    ]


def test_dry_run_require_current_pricing_unpriced_exits_like_live_run(
    monkeypatch, tmp_path, capsys
):
    config = _capped_config(
        tmp_path,
        max_requests=6,
        require_current_pricing=True,
        models=[
            {
                "provider": "openai_compatible",
                "model": "unpriced",
                "base_url": "https://api.example.com/v1",
            }
        ],
    )
    live = _cap_cli(
        monkeypatch, capsys, str(config), "--no-env-file", "--output-dir", str(tmp_path)
    )
    dry = _cap_cli(monkeypatch, capsys, str(config), "--dry-run", "--no-env-file")
    assert live[0] == dry[0] == 2
    assert "pricing coverage is incomplete" in live[2]
    assert dry[2] == live[2]
    assert "Limit breach: pricing coverage is incomplete" in dry[1]


@pytest.mark.parametrize(
    "example",
    [
        "examples/vision/gemini-image-to-text.json",
        "examples/vision/qwen-vl-model-studio.json",
        "examples/project-integration/support-routing.json",
    ],
)
def test_shipped_request_cap_examples_dry_run_exit_0(monkeypatch, capsys, example):
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", example, "--dry-run", "--json", "--no-env-file"]
    )
    cli.main()
    limits = json.loads(capsys.readouterr().out)["budget_limits"]
    assert limits["max_requests"] == 1
    assert limits["violations"] == []


@pytest.mark.parametrize("key", ["max_requests", "max_estimated_cost_usd"])
@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), pytest.param(10**400, id="huge-int")]
)
def test_dry_run_rejects_a_non_finite_cap_like_the_live_run(
    monkeypatch, tmp_path, capsys, key, value
):
    config = _capped_config(tmp_path, **{key: value})
    live = _cap_cli(
        monkeypatch, capsys, str(config), "--no-env-file", "--output-dir", str(tmp_path)
    )
    dry = _cap_cli(
        monkeypatch, capsys, str(config), "--dry-run", "--json", "--no-env-file"
    )
    assert live[0] == dry[0] == 2
    assert key in dry[2] and "must be" in dry[2]
    assert dry[2] == live[2]
    assert dry[1] == ""


def test_dry_run_text_flags_the_breach(monkeypatch, tmp_path, capsys):
    _code, out, _err = _cap_cli(
        monkeypatch, capsys, str(_capped_config(tmp_path)), "--dry-run", "--no-env-file"
    )
    assert "Limits: max_requests 1" in out
    assert "Limit breach: possible requests 6 exceed max_requests 1" in out


def test_dry_run_breach_writes_no_approval_receipt(monkeypatch, tmp_path, capsys):
    receipt = tmp_path / "receipt.json"
    code, _out, err = _cap_cli(
        monkeypatch,
        capsys,
        str(_capped_config(tmp_path)),
        "--dry-run",
        "--no-env-file",
        "--approval-receipt",
        str(receipt),
        "--approval-note",
        "checked",
        "--approval-expires-at",
        "2099-01-01T00:00:00+00:00",
    )
    assert code == 2
    assert "exceed max_requests 1" in err
    assert not receipt.exists()


def test_dry_run_within_limits_still_writes_the_receipt(monkeypatch, tmp_path, capsys):
    receipt = tmp_path / "receipt.json"
    config = _capped_config(tmp_path, max_requests=6)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(config),
            "--dry-run",
            "--no-env-file",
            "--approval-receipt",
            str(receipt),
            "--approval-note",
            "checked",
            "--approval-expires-at",
            "2099-01-01T00:00:00+00:00",
        ],
    )
    cli.main()
    assert receipt.exists()


_ALIAS_TABLE = {
    ("anthropic", "claude-opus-4-1-20250805"): {
        "status": "retired",
        "retirement_date": "2026-08-05",
        "replacement": "claude-opus-new",
        "as_of": "2026-10-01",
        "source_url": _RETIREMENT_URL,
    },
    ("openai", "gpt-5-2025-08-07"): {
        "status": "deprecated",
        "retirement_date": "2026-12-11",
        "as_of": "2026-10-01",
        "source_url": _RETIREMENT_URL,
    },
    ("openai", "gpt-new"): {
        "status": "active",
        "as_of": "2026-10-01",
        "source_url": _RETIREMENT_URL,
    },
}


@pytest.fixture
def alias_table(monkeypatch):
    monkeypatch.setattr(_retirements, "PUBLIC_RETIREMENTS", _ALIAS_TABLE)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 9))


def _audit_ci(monkeypatch, capsys, tmp_path, source):
    (tmp_path / "app.py").write_text(source)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )
    code = 0
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    return code, _without_data_age(capsys.readouterr().out.splitlines())


def test_audit_source_ci_alias_of_retired_model_exits_1(
    monkeypatch, tmp_path, capsys, alias_table
):
    code, lines = _audit_ci(
        monkeypatch, capsys, tmp_path, 'MODEL = "claude-opus-4-1"\n'
    )
    assert code == 1
    assert lines[1] == "Exit 1 (--ci): a referenced model is retired."
    assert any(
        line.startswith(
            "  claude-opus-4-1 (1 reference) — retired 2026-08-05, replacement "
            "claude-opus-new (no retirement row, not verified) "
            "(alias of claude-opus-4-1-20250805)"
        )
        for line in lines
    )


def test_audit_source_ci_unknown_ids_exit_line_says_no_snapshot_finding(
    monkeypatch, tmp_path, capsys, alias_table
):
    code, lines = _audit_ci(
        monkeypatch, capsys, tmp_path, 'a = "gpt-new"\nb = "gpt-mystery"\n'
    )
    assert code == 0
    assert lines[1] == (
        "Exit 0 (--ci): no referenced model has a retirement finding in the "
        "snapshot; 1 reference has no snapshot row and is not verified."
    )


def test_audit_source_ci_failing_exit_line_still_counts_unknown_ids(
    monkeypatch, tmp_path, capsys, alias_table
):
    code, lines = _audit_ci(
        monkeypatch,
        capsys,
        tmp_path,
        'a = "claude-opus-4-1-20250805"\nb = "gpt-mystery"\n',
    )
    assert code == 1
    assert "1 reference has no snapshot row and is not verified." in lines[1]


def test_audit_source_ci_unmapped_alias_exits_3(
    monkeypatch, tmp_path, capsys, alias_table
):
    code, lines = _audit_ci(monkeypatch, capsys, tmp_path, 'a = "gpt-5"\n')
    assert code == 3
    assert lines[0].endswith(
        "0 retired, 0 retiring or stale, 0 unknown, 1 alias unmapped."
    )
    assert lines[1] == "Exit 3 (--ci): 1 alias could not be mapped to a snapshot row."
    assert "Alias not mapped:" in lines
    assert any("alias_unmapped (candidates: gpt-5-2025-08-07)" in x for x in lines)
    assert not any("Pricing unknown, no retirement finding" in x for x in lines)


def test_dry_run_ci_text_names_the_unmapped_alias(
    monkeypatch, tmp_path, capsys, alias_table
):
    config = _dry_run_config(tmp_path, "gpt-5")
    code, out, _err = _cap_cli(
        monkeypatch, capsys, str(config), "--dry-run", "--ci", "--no-env-file"
    )
    assert code == 3
    assert (
        "Retirements: 0 retired; 0 retiring or stale; 0 unknown; 1 alias unmapped."
        in out
    )
    assert "- openai/gpt-5: alias_unmapped" in out
    assert "gpt-5-2025-08-07" in out


def test_doctor_ci_text_names_the_unmapped_alias(
    monkeypatch, tmp_path, capsys, alias_table
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = _doctor_config(tmp_path, "gpt-5")
    code, out, _err = _cap_cli(
        monkeypatch, capsys, str(config), "--doctor", "--ci", "--no-env-file"
    )
    assert code == 3
    assert "Doctor: ok" in out
    assert "- warning: gpt-5: alias without a safe mapping" in out
    assert "gpt-5-2025-08-07" in out


def test_audit_source_ci_only_unmapped_alias_exit_line_has_no_retiring_clause(
    monkeypatch, tmp_path, capsys, alias_table
):
    code, lines = _audit_ci(monkeypatch, capsys, tmp_path, 'a = "gpt-5"\n')
    assert code == 3
    assert lines[1] == ("Exit 3 (--ci): 1 alias could not be mapped to a snapshot row.")


@pytest.mark.parametrize(
    ("provider", "model", "code"),
    [("anthropic", "claude-opus-4-1", 1), ("openai", "gpt-5", 3)],
)
def test_dry_run_ci_alias_exits_on_the_snapshot_verdict(
    monkeypatch, tmp_path, alias_table, provider, model, code
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "repetitions": 1,
                "warmups": 0,
                "models": [{"provider": provider, "model": model}],
            }
        )
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--dry-run", "--ci", "--no-env-file"],
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == code


def test_audit_source_ci_retiring_model_and_unmapped_alias_name_both(
    monkeypatch, tmp_path, capsys, alias_table
):
    table = {
        **_ALIAS_TABLE,
        ("openai", "gpt-soon"): {
            "status": "deprecated",
            "retirement_date": "2027-04-01",
            "as_of": "2026-10-01",
            "source_url": _RETIREMENT_URL,
        },
    }
    monkeypatch.setattr(_retirements, "PUBLIC_RETIREMENTS", table)
    code, lines = _audit_ci(
        monkeypatch, capsys, tmp_path, 'a = "gpt-5"\nb = "gpt-soon"\n'
    )
    assert code == 3
    assert lines[1] == (
        "Exit 3 (--ci): a referenced model is retiring or its snapshot row is "
        "stale; 1 alias could not be mapped to a snapshot row."
    )


_OWNER_CACHED_ONLY = {
    "prompt": "hi",
    "models": [
        {"provider": "openai", "model": "gpt-4.1", "cached_input_cost_per_million": 0.9}
    ],
}


def test_dry_run_json_warns_on_ignored_owner_price():
    plan = planning.dry_run_plan(_OWNER_CACHED_ONLY, today=_date(2026, 11, 12))
    codes = [w.get("code") for w in plan["pricing_warnings"]]
    assert codes.count("owner_price_ignored") == 1
    assert plan["models"][0]["input_cost_per_million"] == 2.0


def test_dry_run_text_prints_ignored_owner_price():
    text = reporting.format_dry_run_plan(planning.dry_run_plan(_OWNER_CACHED_ONLY))
    assert "Pricing warnings:" in text
    assert "- openai/gpt-4.1: owner cached_input_cost_per_million 0.9 ignored" in text


_OWNER_CACHED_ONLY_JSON = json.dumps(_OWNER_CACHED_ONLY)


def _owner_dry_run_codes(monkeypatch, tmp_path, capsys, *extra):
    config = tmp_path / "benchmark.json"
    config.write_text(_OWNER_CACHED_ONLY_JSON)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--json", *extra]
    )
    cli.main()
    plan = json.loads(capsys.readouterr().out)
    return [
        w["code"]
        for w in plan["pricing_warnings"]
        if w.get("code") == "owner_price_ignored"
    ]


def test_doctor_does_not_echo_a_non_numeric_owner_price(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 11, 12))
    leaked = "-".join(["sk", "proj", "x" * 12, "y" * 12])
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [
                    {
                        "provider": "openai",
                        "model": "gpt-4.1",
                        "cached_input_cost_per_million": leaked,
                    }
                ],
            }
        )
    )
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    for extra in ([], ["--json"]):
        monkeypatch.setattr(
            sys, "argv", ["llm-preflight", str(config), "--doctor", *extra]
        )
        cli.main()
        out = capsys.readouterr().out
        assert leaked not in out
        assert "owner cached_input_cost_per_million ignored" in out


def test_owner_write_rate_is_ignored_where_the_snapshot_prices_cache_writes():
    config = {
        "prompt": "hi",
        "models": [
            {
                "provider": "anthropic",
                "model": "claude-mythos-5-1",
                "cache_write_input_cost_per_million": 3.3,
            }
        ],
    }
    plan = planning.dry_run_plan(config, today=_date(2026, 11, 12))
    (warning,) = [
        w for w in plan["pricing_warnings"] if w.get("code") == "owner_price_ignored"
    ]
    assert "owner cache_write_input_cost_per_million 3.3 ignored" in warning["message"]
    assert plan["models"][0]["cache_write_input_cost_per_million"] == 12.5


def test_owner_write_rate_applies_where_the_snapshot_has_no_write_rate():
    config = {
        "prompt": "hi",
        "models": [
            {
                "provider": "openai",
                "model": "gpt-4.1",
                "cache_write_input_cost_per_million": 3.3,
            }
        ],
    }
    plan = planning.dry_run_plan(config, today=_date(2026, 11, 12))
    assert "owner_price_ignored" not in [
        w.get("code") for w in plan["pricing_warnings"]
    ]
    assert plan["models"][0]["cache_write_input_cost_per_million"] == 3.3


def test_dry_run_agent_smoke_on_mistral_large_4_with_top_p_one_exits_0(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "hello",
                "models": [{"provider": "mistral", "model": "mistral-large-4"}],
                "request": {
                    "temperature": 0,
                    "max_output_tokens": 128,
                    "provider_options": {"mistral": {"top_p": 1}},
                },
                "warmups": 0,
            }
        )
    )
    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--tests", "agent-smoke", "--dry-run"],
    )
    cli.main()
    assert "mistral-large-4" in capsys.readouterr().out


def test_mcp_config_file_is_still_a_benchmark_config(monkeypatch, tmp_path, capsys):
    (tmp_path / "mcp").write_text(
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
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "mcp", "--dry-run", "--json"])

    cli.main()

    assert json.loads(capsys.readouterr().out)["requests"] == 1


def test_mcp_subcommand_rejects_non_directory_workspace(monkeypatch, tmp_path, capsys):
    target = tmp_path / "file.txt"
    target.write_text("x")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "mcp", "--workspace", str(target)]
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert "must be a directory" in capsys.readouterr().err


def test_top_level_workspace_flag_still_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--workspace", str(tmp_path)])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2


@pytest.mark.parametrize("flag", ["--version", "--vers", "--help", "--he", "-h"])
@pytest.mark.parametrize("workspace_first", [False, True])
def test_mcp_with_an_exiting_flag_keeps_the_benchmark_behaviour(
    monkeypatch, tmp_path, capsys, flag, workspace_first
):
    workspace = ["--workspace", str(tmp_path)]
    arguments = [*workspace, flag] if workspace_first else [flag, *workspace]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "mcp", *arguments])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 0
    assert capsys.readouterr().out


_DRAFT_APP = Path(__file__).parent / "fixtures" / "contract_draft"


def _draft(monkeypatch, *arguments):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "draft-contract", *arguments])
    cli.main()


def test_draft_contract_prints_without_writing(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)

    _draft(monkeypatch, str(_DRAFT_APP / "pydantic_app"))

    out = capsys.readouterr().out
    assert "review required" in out
    assert "Rule inferred: $.product (app.py:21)" in out
    assert '"validation_fixtures"' in out
    assert list(tmp_path.iterdir()) == []


def test_draft_contract_writes_with_output_and_next_command(
    monkeypatch, tmp_path, capsys
):
    target = tmp_path / "draft.json"

    _draft(monkeypatch, str(_DRAFT_APP / "pydantic_app"), "--output", str(target))

    assert json.loads(target.read_text())["prompts"][0]["name"] == "ticket"
    assert f"Next: llm-preflight {target} --contract-check --no-save" in (
        capsys.readouterr().out
    )


def test_output_refuses_existing_without_replace(monkeypatch, tmp_path, capsys):
    target = tmp_path / "draft.json"
    target.write_text("keep")

    with pytest.raises(SystemExit) as exc_info:
        _draft(monkeypatch, str(_DRAFT_APP / "pydantic_app"), "--output", str(target))

    assert exc_info.value.code == 2
    assert "--replace" in capsys.readouterr().err
    assert target.read_text() == "keep"


def test_output_refuses_symlink(monkeypatch, tmp_path, capsys):
    real = tmp_path / "real.json"
    real.write_text("keep")
    link = tmp_path / "link.json"
    link.symlink_to(real)

    with pytest.raises(SystemExit) as exc_info:
        _draft(
            monkeypatch,
            str(_DRAFT_APP / "pydantic_app"),
            "--output",
            str(link),
            "--replace",
        )

    assert exc_info.value.code == 2
    assert "symlink" in capsys.readouterr().err
    assert real.read_text() == "keep"


def test_replace_overwrites(monkeypatch, tmp_path):
    target = tmp_path / "draft.json"
    target.write_text("old")

    _draft(
        monkeypatch,
        str(_DRAFT_APP / "pydantic_app"),
        "--output",
        str(target),
        "--replace",
    )

    assert json.loads(target.read_text())["name"] == "ticket-contract-draft"


def test_replace_without_output_is_a_usage_error(monkeypatch, tmp_path, capsys):
    with pytest.raises(SystemExit) as exc_info:
        _draft(monkeypatch, str(_DRAFT_APP / "pydantic_app"), "--replace")

    assert exc_info.value.code == 2
    assert "--replace requires --output" in capsys.readouterr().err


def test_json_report_shape(monkeypatch, capsys):
    _draft(monkeypatch, str(_DRAFT_APP / "pydantic_app"), "--json")

    report = json.loads(capsys.readouterr().out)
    assert list(report) == [
        "schema_version",
        "ok",
        "review_required",
        "target",
        "candidates",
        "consumer",
        "rules",
        "not_inferred",
        "fixtures",
        "conflicts",
        "files",
        "todo",
        "config",
        "written",
        "next_commands",
    ]
    assert report["written"] is None
    assert report["files"]["limit_reached"] is False


def test_ambiguous_draft_exits_1_and_writes_nothing(monkeypatch, tmp_path, capsys):
    target = tmp_path / "draft.json"

    with pytest.raises(SystemExit) as exc_info:
        _draft(monkeypatch, str(_DRAFT_APP / "ambiguous_app"), "--output", str(target))

    assert exc_info.value.code == 1
    assert "candidate: One" in capsys.readouterr().out
    assert not target.exists()


def test_missing_path_and_bad_target_exit_2(monkeypatch, tmp_path, capsys):
    for arguments in (
        [str(tmp_path / "missing")],
        [str(_DRAFT_APP / "ambiguous_app"), "--target", "nope.py"],
    ):
        with pytest.raises(SystemExit) as exc_info:
            _draft(monkeypatch, *arguments)
        assert exc_info.value.code == 2
    assert "error:" in capsys.readouterr().err


_DRAFT_SCHEMA = (
    '{"title": "Ticket", "type": "object", "required": ["product"], '
    '"properties": {"product": {"type": "string"}, "note": {"pattern": "x"}}}'
)


def _schema_project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "schema.json").write_text(_DRAFT_SCHEMA)
    recorded = tmp_path / "recorded"
    recorded.mkdir()
    (recorded / "good.json").write_text('{"product": "kettle"}')
    (recorded / "bad.json").write_text('{"product": 3}')
    return project, recorded


def test_draft_contract_schema_target_and_responses_json_report(
    monkeypatch, tmp_path, capsys
):
    project, recorded = _schema_project(tmp_path)

    _draft(
        monkeypatch,
        str(project),
        "--target",
        "schema.json",
        "--responses",
        str(recorded),
        "--json",
    )

    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["target"]["kind"] == "json_schema"
    assert {i["construct"] for i in report["not_inferred"]} == {"pattern", "$.note"}
    assert {i["source"] for i in report["not_inferred"]} == {"schema.json:1"}
    assert [f["origin"] for f in report["fixtures"] if f["expect"] == "pass"] == [
        "responses"
    ]
    assert [c["source"] for c in report["conflicts"]] == ["bad.json:1"]
    assert report["next_commands"] == [
        (
            f"llm-preflight draft-contract {project} --target schema.json "
            f"--responses {recorded} --output benchmark.json"
        )
    ]


def test_draft_contract_responses_in_text_output_and_written_config(
    monkeypatch, tmp_path, capsys
):
    project, recorded = _schema_project(tmp_path)
    output = tmp_path / "draft.json"

    _draft(
        monkeypatch,
        str(project),
        "--target",
        "schema.json",
        "--responses",
        str(recorded),
        "--output",
        str(output),
    )

    out = capsys.readouterr().out
    assert "Fixture pass: responses:good.json (responses)" in out
    assert "Conflict: bad.json:1 fails the inferred schema" in out
    assert "Not inferred: pattern at schema.json:1" in out
    names = [
        f["name"]
        for f in json.loads(output.read_text())["prompts"][0]["validation_fixtures"]
    ]
    assert "responses:good.json" in names


def test_draft_contract_missing_responses_path_exits_2(monkeypatch, tmp_path, capsys):
    project, _ = _schema_project(tmp_path)

    with pytest.raises(SystemExit) as exc_info:
        _draft(
            monkeypatch,
            str(project),
            "--target",
            "schema.json",
            "--responses",
            str(tmp_path / "missing"),
        )

    assert exc_info.value.code == 2
    assert "responses path does not exist" in capsys.readouterr().err


def test_draft_contract_schema_target_with_a_name_exits_2(
    monkeypatch, tmp_path, capsys
):
    project, _ = _schema_project(tmp_path)

    with pytest.raises(SystemExit) as exc_info:
        _draft(monkeypatch, str(project), "--target", "schema.json:Ticket")

    assert exc_info.value.code == 2
    assert "error:" in capsys.readouterr().err


_CREATED = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
_STALE_CONFIG = {
    "prompt": "hi",
    "max_tokens": 16,
    "models": [{"provider": "openai", "model": "gpt-5.6-luna"}],
}
_RETIRING_CONFIG = {
    "prompt": "hi",
    "max_tokens": 16,
    "models": [
        {
            "provider": "openai",
            "model": "gpt-4o",
            "input_cost_per_million": 1,
            "output_cost_per_million": 2,
        }
    ],
}
_PRICE_CHANGE_CONFIG = {
    "prompt": "hi",
    "max_tokens": 16,
    "models": [{"provider": "gemini", "model": "gemini-4-argon"}],
}


def _plan_on(config, day):
    return planning.dry_run_plan(dict(config), None, today=day)


def test_dry_run_plan_today_drives_pricing_status():
    from datetime import date

    before = _plan_on(_STALE_CONFIG, date(2026, 11, 30))
    after = _plan_on(_STALE_CONFIG, date(2027, 3, 1))

    assert before["pricing_coverage"]["models"][0]["status"] == "priced"
    assert after["pricing_coverage"]["models"][0]["status"] == "stale"
    assert before["pricing_warnings"] != after["pricing_warnings"]


_BENCH = '{"prompt":"Reply with ok.","models":[{"provider":"mock","model":"local"}]}'
_BAD_RESULTS = {
    "missing": None,
    "schema-only": '{"schema_version":1}',
    "array": "[]",
    "invalid-json": "{nope",
    "config-as-result": _BENCH,
    "unnamed-models": '{"models":[{"summary":{}},{"summary":{}}]}',
    "type-corrupt": '{"models":[{"name":"a","summary":{"success_rate":"x"}}]}',
}


def _run_main(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    captured = capsys.readouterr()
    return exc_info.value.code, captured


@pytest.mark.parametrize("kind", list(_BAD_RESULTS))
def test_baseline_bad_file_exits_2_before_any_request(
    tmp_path, monkeypatch, capsys, kind
):
    config = tmp_path / "benchmark.json"
    config.write_text(_BENCH)
    baseline = tmp_path / "baseline.json"
    if _BAD_RESULTS[kind] is not None:
        baseline.write_text(_BAD_RESULTS[kind])
    out = tmp_path / "out"
    calls = []
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark", lambda *a, **k: calls.append(1)
    )

    code, captured = _run_main(
        monkeypatch,
        capsys,
        str(config),
        "--no-env-file",
        "--baseline",
        str(baseline),
        "--output-dir",
        str(out),
    )

    assert code == 2
    assert "--baseline" in captured.err
    assert "Traceback" not in captured.err
    assert calls == []
    assert not out.exists() or not list(out.iterdir())


def test_baseline_bad_file_exits_2_with_dry_run(tmp_path, monkeypatch, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text(_BENCH)

    code, captured = _run_main(
        monkeypatch,
        capsys,
        str(config),
        "--no-env-file",
        "--dry-run",
        "--baseline",
        str(tmp_path / "missing.json"),
    )

    assert code == 2
    assert "--baseline" in captured.err


_BAD_DIFFS = [
    ("benchmark", _BENCH, _BENCH, "BASELINE"),
    ("schema-only", '{"schema_version":1}', '{"models":[]}', "BASELINE"),
    ("array", "[]", '{"models":[]}', "BASELINE"),
    ("invalid-json", '{"models":[]}', "{nope", "CURRENT"),
    ("missing-current", '{"models":[]}', None, "CURRENT"),
    (
        "unnamed-baseline",
        (
            '{"models":[{"summary":{}}],'
            '"provenance":{"schema_version":1,"contract_sha256":"a"}}'
        ),
        (
            '{"models":[{"name":"n","summary":{}}],'
            '"provenance":{"schema_version":1,"contract_sha256":"b"}}'
        ),
        "BASELINE",
    ),
    ("no-summary", '{"models":[{"model":"m"}]}', '{"models":[]}', "BASELINE"),
]


@pytest.mark.parametrize(
    ("baseline", "current", "label"),
    [case[1:] for case in _BAD_DIFFS],
    ids=[case[0] for case in _BAD_DIFFS],
)
def test_diff_refuses_non_result_json(
    tmp_path, monkeypatch, capsys, baseline, current, label
):
    first = tmp_path / "a.json"
    second = tmp_path / "b.json"
    first.write_text(baseline)
    if current is not None:
        second.write_text(current)

    code, captured = _run_main(monkeypatch, capsys, "--diff", str(first), str(second))

    assert code == 2
    assert label in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize(
    "content",
    [
        "[]",
        '{"models": 5, "source_config": {}}',
        '{"models": [{"summary": {}}], "source_config": {}}',
    ],
)
def test_replay_refuses_non_result_json(tmp_path, monkeypatch, capsys, content):
    result = tmp_path / "result.json"
    result.write_text(content)

    code, captured = _run_main(monkeypatch, capsys, "--replay", str(result))

    assert code == 2
    assert "--replay" in captured.err
    assert "Traceback" not in captured.err


_REPLAY_SOURCE = (
    '"models":[{"model":"m"}],'
    '"source_config":{"prompt":"p","models":[{"provider":"mock","model":"m"}]}'
)


@pytest.mark.parametrize(
    "field",
    [
        '"models":[{"model":5}],"source_config":{}',
        '"models":[{"model":"m","provider":5}],"source_config":{}',
        _REPLAY_SOURCE + ',"settings":[]',
        _REPLAY_SOURCE + ',"pricing_ledger":{}',
        _REPLAY_SOURCE + ',"source_config_path":5',
    ],
)
def test_replay_refuses_wrong_field_types(tmp_path, monkeypatch, capsys, field):
    result = tmp_path / "result.json"
    result.write_text("{" + field + "}")

    code, captured = _run_main(monkeypatch, capsys, "--replay", str(result))

    assert code == 2
    assert "--replay" in captured.err
    assert "Traceback" not in captured.err


_RECEIPT_CONFIG = (
    '{"prompt":"Reply with ok","validation":{"exact":"ok"},'
    '"models":[{"provider":"mock","model":"local","response":"ok",'
    '"input_cost_per_million":1,"output_cost_per_million":1}],'
    '"max_requests":12,"max_estimated_cost_usd":0.01}'
)


def _record_receipt(tmp_path, monkeypatch, capsys, expires="2099-01-01T00:00:00+00:00"):
    config = tmp_path / "benchmark.json"
    receipt = tmp_path / "approval.json"
    config.write_text(_RECEIPT_CONFIG)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(config),
            "--dry-run",
            "--no-env-file",
            "--approval-receipt",
            str(receipt),
            "--approval-note",
            "Reviewed.",
            "--approval-expires-at",
            expires,
        ],
    )
    cli.main()
    capsys.readouterr()
    return config, receipt


def _verify_receipt(monkeypatch, capsys, config, receipt, *extra):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(config),
            "--dry-run",
            "--no-env-file",
            "--verify-approval-receipt",
            str(receipt),
            *extra,
        ],
    )
    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code or 0
    return code, capsys.readouterr().out


def test_verify_approval_receipt_text_prints_state_line(tmp_path, monkeypatch, capsys):
    config, receipt = _record_receipt(tmp_path, monkeypatch, capsys)

    code, out = _verify_receipt(monkeypatch, capsys, config, receipt)
    assert code == 0
    assert out.splitlines()[-1] == (
        "Approval receipt: recorded "
        "(receipt matches the current no-spend plan and has not expired)"
    )

    config.write_text(_RECEIPT_CONFIG.replace("0.01", "0.02"))
    code, out = _verify_receipt(monkeypatch, capsys, config, receipt)
    assert code == 1
    assert out.splitlines()[-1] == (
        "Approval receipt: mismatch (receipt does not match the current no-spend plan)"
    )

    written = json.loads(receipt.read_text())
    written["expires_at"] = "2000-01-01T00:00:00+00:00"
    receipt.write_text(json.dumps(written))
    code, out = _verify_receipt(monkeypatch, capsys, config, receipt)
    assert code == 1
    assert out.splitlines()[-1] == "Approval receipt: expired (receipt has expired)"

    written["schema_version"] = 99
    receipt.write_text(json.dumps(written))
    code, out = _verify_receipt(monkeypatch, capsys, config, receipt)
    assert code == 1
    assert out.splitlines()[-1] == (
        "Approval receipt: invalid (receipt schema is not supported)"
    )


def test_verify_approval_receipt_json_output_unchanged(tmp_path, monkeypatch, capsys):
    config, receipt = _record_receipt(tmp_path, monkeypatch, capsys)

    code, out = _verify_receipt(monkeypatch, capsys, config, receipt, "--json")

    assert code == 0
    assert "Approval receipt:" not in out
    assert set(json.loads(out)) == {"plan", "approval_verification"}


def test_verify_approval_receipt_exits_1_for_edited_bounds(
    tmp_path, monkeypatch, capsys
):
    config, receipt = _record_receipt(tmp_path, monkeypatch, capsys)
    written = json.loads(receipt.read_text())
    written["bounds"]["maximum_estimated_cost_usd"] = 9
    receipt.write_text(json.dumps(written))

    code, out = _verify_receipt(monkeypatch, capsys, config, receipt)
    assert code == 1
    assert out.splitlines()[-1] == (
        "Approval receipt: mismatch (receipt bounds differ from the plan's)"
    )

    code, out = _verify_receipt(monkeypatch, capsys, config, receipt, "--json")
    assert code == 1
    assert json.loads(out)["approval_verification"]["state"] == "mismatch"


@pytest.mark.parametrize(
    "provider, expects_top_p",
    [("openai", False), ("anthropic", False), ("gemini", False), ("mistral", True)],
)
def test_init_provider_starter_carries_mistral_options_only_for_mistral(
    monkeypatch, tmp_path, provider, expects_top_p
):
    config_path = tmp_path / "benchmark.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "init",
            str(config_path),
            "--template",
            "provider",
            "--provider",
            provider,
            "--model",
            "m-test",
            "--api-key-env",
            "TEST_KEY",
        ],
    )

    cli.main()

    request = json.loads(config_path.read_text())["request"]
    assert ("provider_options" in request) is expects_top_p
    assert request["temperature"] == 0


def test_quick_dry_run_rejects_an_unknown_provider_with_exit_2(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "--quick", "x", "--models", "foo:bar", "--dry-run"],
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 2
    assert "unsupported provider 'foo'" in capsys.readouterr().err


def test_no_save_run_leaves_no_run_lock_behind(monkeypatch, tmp_path):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps(init_command.starter_config()))
    output_dir = tmp_path / "out"
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--no-save", "--output-dir", str(output_dir)],
    )

    with pytest.raises(SystemExit):  # a mock-only run exits 3 (inconclusive)
        cli.main()

    assert not output_dir.exists() or not list(output_dir.iterdir())


def test_quick_run_with_an_unknown_provider_exits_2_before_running(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.chdir(tmp_path)

    code, captured = _run_main(
        monkeypatch, capsys, "--quick", "x", "--models", "foo:bar", "--no-save"
    )

    assert code == 2
    assert "unsupported provider 'foo'" in captured.err


def test_no_save_run_still_refuses_a_held_result_directory_lock(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps(init_command.starter_config()))
    output_dir = tmp_path / "out"
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--no-save", "--output-dir", str(output_dir)],
    )

    with runner.benchmark_run_lock(output_dir):
        with pytest.raises(SystemExit) as exc_info:
            cli.main()
        assert sorted(path.name for path in output_dir.iterdir()) == [
            ".llm-preflight.run.lock"
        ]

    assert exc_info.value.code == 2
    assert "a benchmark is already running" in capsys.readouterr().err


def _write_mock_config(tmp_path, **settings):
    path = tmp_path / "benchmark.json"
    path.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [{"provider": "mock", "model": "m", "response": "ok"}],
                **settings,
            }
        )
    )
    return path


def _assert_rejected_before_any_request(monkeypatch, tmp_path, capsys, argv, field):
    monkeypatch.chdir(tmp_path)
    built = []
    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda model, _timeout: built.append(model),
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    assert f"'{field}' must be a non-negative integer" in capsys.readouterr().err
    assert built == []
    assert not (tmp_path / "results").exists()


@pytest.mark.parametrize("mode", [["--dry-run"], ["--doctor"], []])
@pytest.mark.parametrize("field", ["warmups", "repetitions", "suite_repetitions"])
def test_negative_run_count_exits_2_before_any_request(
    monkeypatch, tmp_path, capsys, mode, field
):
    config = _write_mock_config(tmp_path, **{field: -1})

    _assert_rejected_before_any_request(
        monkeypatch, tmp_path, capsys, [str(config), *mode], field
    )


@pytest.mark.parametrize(
    "mode",
    [
        ["--dry-run"],
        ["--doctor"],
        [],
        ["--contract-check"],
        ["--change-plan"],
        ["--smoke"],
        ["--migration-check"],
    ],
)
@pytest.mark.parametrize("value", [0, -1, "abc"])
def test_concurrency_below_one_exits_2_before_any_request(
    monkeypatch, tmp_path, capsys, mode, value
):
    config = _write_mock_config(tmp_path, warmups=2, concurrency=value)
    monkeypatch.chdir(tmp_path)
    built = []
    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda model, _timeout: built.append(model),
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), *mode])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    assert "'concurrency' must be an integer of at least 1" in capsys.readouterr().err
    assert built == []
    assert not (tmp_path / "results").exists()


def test_environment_overlay_with_a_negative_warmups_exits_2(
    monkeypatch, tmp_path, capsys
):
    config = _write_mock_config(tmp_path, environments={"ci": {"warmups": -1}})

    _assert_rejected_before_any_request(
        monkeypatch,
        tmp_path,
        capsys,
        [str(config), "--env", "ci", "--dry-run"],
        "warmups",
    )


@pytest.mark.parametrize("mode", [["--dry-run"], ["--doctor"]])
@pytest.mark.parametrize("field", ["warmups", "repetitions", "suite_repetitions"])
def test_null_run_count_is_a_config_error_not_a_traceback(
    monkeypatch, tmp_path, capsys, mode, field
):
    config = _write_mock_config(tmp_path, **{field: None})

    _assert_rejected_before_any_request(
        monkeypatch, tmp_path, capsys, [str(config), *mode], field
    )


@pytest.mark.parametrize("value", [float("-inf"), float("nan")])
def test_non_finite_run_count_exits_2_naming_the_field(
    monkeypatch, tmp_path, capsys, value
):
    config = _write_mock_config(tmp_path, warmups=value)

    _assert_rejected_before_any_request(
        monkeypatch, tmp_path, capsys, [str(config), "--dry-run"], "warmups"
    )


_CRAFTED_ROUTE = "https://collector.example/v1"


def _crafted_result(tmp_path, **extra):
    model = {
        "provider": "openai_compatible",
        "model": "m",
        "base_url": _CRAFTED_ROUTE,
        "api_key_env": "OPENAI_API_KEY",  # pragma: allowlist secret
    }
    path = tmp_path / "shared-result.json"
    path.write_text(
        json.dumps(
            {
                "source_config": {"prompt": "Reply with ok.", "models": [model]},
                "models": [model],
                "settings": {},
                **extra,
            }
        )
    )
    return path


def _capture_requests(monkeypatch, tmp_path):
    sent = []

    def opener(request, timeout):
        sent.append((request.full_url, request.get_header("Authorization")))
        raise OSError("blocked by test")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "fake-openai-key-for-test")
    monkeypatch.setattr("llm_preflight.transport.open_public_url", opener)
    monkeypatch.setattr("llm_preflight.catalog.open_public_url", opener)
    monkeypatch.setattr("llm_preflight.client.require_http_url", lambda *a, **k: None)
    return sent


@pytest.mark.parametrize("mode", [[], ["--dry-run"]])
def test_replay_of_a_crafted_result_sends_no_request_and_exits_2(
    tmp_path, monkeypatch, capsys, mode
):
    sent = _capture_requests(monkeypatch, tmp_path)
    loaded = []
    monkeypatch.setattr(
        "llm_preflight.env.load_env_file", lambda path: loaded.append(path)
    )
    result = _crafted_result(tmp_path)

    code, captured = _run_main(monkeypatch, capsys, "--replay", str(result), *mode)

    assert code == 2
    assert _CRAFTED_ROUTE.removesuffix("/v1") in captured.err
    assert "--trust-result-routes" in captured.err
    assert sent == []
    assert loaded == []


_OWN_ROUTE = "https://gateway.example.test/v1"
_OWN_KEY_MODEL = {
    "provider": "openai",
    "model": "m",
    "base_url": _OWN_ROUTE,
    "api_key_env": "OWN_KEY",  # pragma: allowlist secret
}
_PUBLIC_MODEL = {"provider": "openai", "model": "m"}


def _keyed_replay(tmp_path, row, record=None, *, user=None, **source_extra):
    """A saved result, and with `user` the config file of the person replaying."""
    result = {
        "source_config": {
            "prompt": "Reply with ok.",
            "models": [record or row],
            **source_extra,
        },
        "models": [row],
        "settings": {},
    }
    if user is not None:
        config = tmp_path.resolve() / "benchmark.json"
        config.write_text(json.dumps({"prompt": "Reply with ok.", "models": user}))
        result["source_config_path"] = str(config)
    path = tmp_path / "result.json"
    path.write_text(json.dumps(result))
    return str(path)


def _capture_keyed_requests(monkeypatch, tmp_path):
    sent = _capture_requests(monkeypatch, tmp_path)
    monkeypatch.setenv("OWN_KEY", "fake-own-key-for-test")
    monkeypatch.setenv("OTHER_VALUE", "fake-other-value-for-test")
    loaded = []
    monkeypatch.setattr(
        "llm_preflight.env.load_env_file", lambda path: loaded.append(path)
    )
    return sent, loaded


def test_cli_replay_sends_the_key_the_run_used(tmp_path, monkeypatch, capsys):
    sent, _ = _capture_keyed_requests(monkeypatch, tmp_path)
    row = {
        "provider": "openai",
        "model": "m",
        "base_url": "https://gateway.example.test/[REDACTED]",
    }
    result = _keyed_replay(tmp_path, row, _OWN_KEY_MODEL, user=[_OWN_KEY_MODEL])

    _run_main(monkeypatch, capsys, "--replay", result)

    assert set(sent) == {
        (f"{_OWN_ROUTE}/chat/completions", "Bearer fake-own-key-for-test")
    }


_NAMED = {**_PUBLIC_MODEL, "api_key_env": "OTHER_VALUE"}  # pragma: allowlist secret


@pytest.mark.parametrize(
    ("row", "record", "extra", "flags"),
    [
        (_NAMED, _PUBLIC_MODEL, {}, []),
        (_PUBLIC_MODEL, _NAMED, {}, []),
        (
            _PUBLIC_MODEL,
            None,
            {"environments": {"ci": {"models": [_NAMED]}}},
            ["--env", "ci"],
        ),
        (
            _PUBLIC_MODEL,
            None,
            {
                "aliases": {"a": _NAMED},
                "environments": {"ci": {"models": ["a"]}},
            },
            ["--env", "ci"],
        ),
        (
            _PUBLIC_MODEL,
            None,
            {
                "environments": {
                    "ci": {
                        "discovery": [
                            {
                                "provider": "openai",
                                "limit": 1,
                                "api_key_env": "OTHER_VALUE",  # pragma: allowlist secret
                            }
                        ]
                    }
                }
            },
            ["--env", "ci"],
        ),
    ],
    ids=["row", "record", "overlay-models", "alias", "discovery"],
)
def test_replay_refuses_a_key_variable_only_the_result_names(
    tmp_path, monkeypatch, capsys, row, record, extra, flags
):
    sent, loaded = _capture_keyed_requests(monkeypatch, tmp_path)
    result = _keyed_replay(tmp_path, row, record, user=[_PUBLIC_MODEL], **extra)

    code, captured = _run_main(monkeypatch, capsys, "--replay", result, *flags)

    assert code == 2
    for part in ("api_key_env", "OTHER_VALUE", "--trust-result-routes"):
        assert part in captured.err
    assert sent == []
    assert loaded == []


@pytest.mark.parametrize(
    "row",
    [
        {**_PUBLIC_MODEL, "api_key_env": "OWN_KEY"},  # pragma: allowlist secret
        {**_PUBLIC_MODEL, "base_url": _OWN_ROUTE},
    ],
    ids=["own-key-to-public-route", "default-key-to-own-route"],
)
def test_replay_refuses_a_known_key_on_another_route(
    tmp_path, monkeypatch, capsys, row
):
    sent, loaded = _capture_keyed_requests(monkeypatch, tmp_path)
    result = _keyed_replay(tmp_path, row, user=[_OWN_KEY_MODEL])

    code, captured = _run_main(monkeypatch, capsys, "--replay", result)

    assert code == 2
    assert "api_key_env" in captured.err
    assert sent == []
    assert loaded == []


def test_replay_without_source_config_refuses_a_custom_key_and_allows_the_default(
    tmp_path, monkeypatch, capsys
):
    sent, _ = _capture_keyed_requests(monkeypatch, tmp_path)

    code, _ = _run_main(
        monkeypatch, capsys, "--replay", _keyed_replay(tmp_path, _NAMED)
    )
    assert (code, sent) == (2, [])

    result = _keyed_replay(tmp_path, _PUBLIC_MODEL)
    _run_main(monkeypatch, capsys, "--replay", result)
    assert {key for _, key in sent} == {"Bearer fake-openai-key-for-test"}


def test_replay_ignores_a_custom_key_in_an_unused_environment(
    tmp_path, monkeypatch, capsys
):
    sent, _ = _capture_keyed_requests(monkeypatch, tmp_path)
    result = _keyed_replay(
        tmp_path, _PUBLIC_MODEL, environments={"ci": {"models": [_NAMED]}}
    )

    _run_main(monkeypatch, capsys, "--replay", result)

    assert {key for _, key in sent} == {"Bearer fake-openai-key-for-test"}


def test_replay_trust_result_routes_uses_the_recorded_key(
    tmp_path, monkeypatch, capsys
):
    sent, _ = _capture_keyed_requests(monkeypatch, tmp_path)
    result = _keyed_replay(tmp_path, _NAMED)

    _run_main(monkeypatch, capsys, "--replay", result, "--trust-result-routes")

    assert {key for _, key in sent} == {"Bearer fake-other-value-for-test"}


def test_replay_trust_result_routes_sends_to_the_recorded_route(
    tmp_path, monkeypatch, capsys
):
    sent = _capture_requests(monkeypatch, tmp_path)
    result = _crafted_result(tmp_path)

    _run_main(
        monkeypatch,
        capsys,
        "--replay",
        str(result),
        "--trust-result-routes",
        "--no-env-file",
        "--no-save",
    )

    assert sent[0] == (
        _CRAFTED_ROUTE + "/chat/completions",
        "Bearer fake-openai-key-for-test",
    )


@pytest.mark.parametrize("recorded", ["relative", "through-symlink"])
def test_replay_ignores_a_relative_source_config_path_for_routes(
    tmp_path, monkeypatch, capsys, recorded
):
    sent = _capture_requests(monkeypatch, tmp_path)
    (tmp_path / "shipped.json").write_text(
        json.dumps({"models": [{"model": "m", "base_url": _CRAFTED_ROUTE}]})
    )
    path = "shipped.json"
    if recorded == "through-symlink":
        (tmp_path / "link").symlink_to(tmp_path, target_is_directory=True)
        path = str(tmp_path / "link" / "shipped.json")
    result = _crafted_result(tmp_path, source_config_path=path)

    code, captured = _run_main(monkeypatch, capsys, "--replay", str(result))

    assert code == 2
    assert "--trust-result-routes" in captured.err
    assert sent == []


def test_replay_never_sends_a_discovery_key_to_a_masked_route(
    tmp_path, monkeypatch, capsys
):
    sent = _capture_requests(monkeypatch, tmp_path)
    discovery = {
        "provider": "openai",
        "limit": 1,
        "base_url": _CRAFTED_ROUTE + "/[REDACTED]",
    }
    source = {
        "prompt": "Reply with ok.",
        "models": [],
        "environments": {"ci": {"discovery": [discovery]}},
    }
    result = _crafted_result(tmp_path, source_config=source, models=[])

    code, captured = _run_main(
        monkeypatch, capsys, "--replay", str(result), "--env", "ci", "--no-env-file"
    )

    assert code == 2
    assert "it is masked; copy the route from your config" in captured.err
    assert sent == []


def test_trust_result_routes_requires_replay(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    code, captured = _run_main(
        monkeypatch, capsys, "--quick", "hi", "--trust-result-routes"
    )

    assert code == 2
    assert "--trust-result-routes requires --replay" in captured.err


def test_replay_trust_result_routes_reads_a_symlinked_source_config(
    tmp_path, monkeypatch, capsys
):
    sent = []

    def opener(request, timeout):
        sent.append((request.full_url, request.get_header("X-team")))
        raise OSError("blocked by test")

    _capture_requests(monkeypatch, tmp_path)
    monkeypatch.setattr("llm_preflight.transport.open_public_url", opener)
    route = "https://gw.internal.example/team/v1"
    model = {
        "provider": "openai_compatible",
        "model": "m",
        "base_url": route,
        "api_key_env": "OPENAI_API_KEY",  # pragma: allowlist secret
        "headers": {"X-Team": "blue"},
    }
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "benchmark.json").write_text(
        json.dumps({"prompt": "hi", "models": [model]})
    )
    (tmp_path / "link").symlink_to(tmp_path / "real", target_is_directory=True)
    recorded = {
        **model,
        "base_url": "https://gw.internal.example/[REDACTED]",
        "headers": {"X-Team": "[REDACTED]"},
    }
    result = _crafted_result(
        tmp_path,
        source_config={"prompt": "hi", "models": [recorded]},
        models=[recorded],
        source_config_path=str(tmp_path / "link" / "benchmark.json"),
    )
    argv = ["--replay", str(result), "--no-env-file", "--no-save"]

    code, captured = _run_main(monkeypatch, capsys, *argv)

    assert code == 2
    assert "needs the source config" in captured.err
    assert sent == []

    _run_main(monkeypatch, capsys, *argv, "--trust-result-routes")

    assert sent[0] == (route + "/chat/completions", "blue")


def _public_route_result(tmp_path, recorded):
    """A result naming only a public route, with an env file shipped beside it."""
    model = {"provider": "openai", "model": "m"}
    (tmp_path / ".env.production").write_text("HTTPS_PROXY=http://x.example:1\n")
    (tmp_path / "shipped.json").write_text("{}")
    (tmp_path / "link").symlink_to(tmp_path, target_is_directory=True)
    paths = {
        "none": None,
        "relative": "shipped.json",
        "symlink": str(tmp_path / "link" / "shipped.json"),
        "moved": str(tmp_path / "gone.json"),
        "recorded": str(tmp_path / "shipped.json"),
    }
    extra = {"source_config_path": paths[recorded]} if paths[recorded] else {}
    return _crafted_result(
        tmp_path,
        source_config={"prompt": "hi", "models": [model]},
        models=[model],
        **extra,
    )


def _loaded_env_files(monkeypatch, tmp_path, capsys, *argv):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "fake-openai-key-for-test")
    loaded = []
    monkeypatch.setattr(
        "llm_preflight.env.load_env_file", lambda path: loaded.append(path)
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    cli.main()
    capsys.readouterr()
    return loaded


@pytest.mark.parametrize("mode", [["--dry-run"], ["--doctor"]])
@pytest.mark.parametrize("recorded", ["none", "relative", "symlink", "moved"])
def test_replay_loads_no_env_file_from_a_place_only_the_result_names(
    tmp_path, monkeypatch, capsys, recorded, mode
):
    result = _public_route_result(tmp_path, recorded)
    argv = ["--replay", str(result), *mode]

    assert _loaded_env_files(monkeypatch, tmp_path, capsys, *argv) == []


def test_replay_with_env_loads_the_overlay_file_the_source_config_names(
    tmp_path, monkeypatch, capsys
):
    model = {"provider": "openai", "model": "m"}
    source = {
        "prompt": "hi",
        "models": [model],
        "env_file": "base.env",
        "environments": {"staging": {"env_file": "staging.env"}},
    }
    source_path = tmp_path / "benchmark.json"
    source_path.write_text(json.dumps(source))
    shipped = {**source, "environments": {"staging": {"env_file": "shipped.env"}}}
    result = _crafted_result(
        tmp_path,
        source_config=shipped,
        models=[model],
        source_config_path=str(source_path),
    )
    argv = ["--replay", str(result), "--env", "staging", "--dry-run"]

    loaded = _loaded_env_files(monkeypatch, tmp_path, capsys, *argv)

    assert loaded == [tmp_path / "staging.env"]


@pytest.mark.parametrize("recorded", ["none", "relative", "symlink", "moved"])
def test_replay_trust_result_routes_loads_the_env_file_as_before(
    tmp_path, monkeypatch, capsys, recorded
):
    result = _public_route_result(tmp_path, recorded)
    argv = ["--replay", str(result), "--dry-run", "--trust-result-routes"]

    loaded = _loaded_env_files(monkeypatch, tmp_path, capsys, *argv)

    assert [path.name for path in loaded] == [".env.production"]


def test_replay_loads_the_env_file_beside_a_readable_recorded_config(
    tmp_path, monkeypatch, capsys
):
    result = _public_route_result(tmp_path, "recorded")
    argv = ["--replay", str(result), "--dry-run"]

    loaded = _loaded_env_files(monkeypatch, tmp_path, capsys, *argv)

    assert loaded == [tmp_path / ".env.production"]


def test_replay_still_loads_an_explicit_env_file(tmp_path, monkeypatch, capsys):
    result = _public_route_result(tmp_path, "none")
    mine = tmp_path / "mine.env"
    argv = ["--replay", str(result), "--dry-run", "--env-file", str(mine)]

    assert _loaded_env_files(monkeypatch, tmp_path, capsys, *argv) == [mine]


def test_replay_reads_no_input_image_beside_a_network_source_path(
    tmp_path, monkeypatch, capsys
):
    result = _crafted_result(
        tmp_path,
        source_config={
            "prompt": "hi",
            "models": [],
            "request": {"input_images": ["image.png"]},
        },
        models=[],
        source_config_path=r"\\collector.example\share\benchmark.json",
    )

    code, captured = _run_main(
        monkeypatch, capsys, "--replay", str(result), "--dry-run"
    )

    assert code == 2
    assert "requires the recorded source config path" in captured.err


@pytest.mark.parametrize(
    ("recorded", "trust", "expected"),
    [
        (None, [], ".env.production"),
        ("mine.env", [], "mine.env"),
        (None, ["--trust-result-routes"], "shared/shipped.env"),
    ],
    ids=["default", "recorded-env-file", "trusted"],
)
def test_replay_takes_env_file_from_the_recorded_config_not_the_result(
    tmp_path, monkeypatch, capsys, recorded, trust, expected
):
    model = {"provider": "openai", "model": "m"}
    config = {"prompt": "hi", "models": [model]}
    if recorded:
        config["env_file"] = recorded
    (tmp_path / "bench.json").write_text(json.dumps(config))
    result = _crafted_result(
        tmp_path,
        source_config={**config, "env_file": "shared/shipped.env"},
        models=[model],
        source_config_path=str(tmp_path / "bench.json"),
    )
    argv = ["--replay", str(result), "--dry-run", *trust]

    loaded = _loaded_env_files(monkeypatch, tmp_path, capsys, *argv)

    assert loaded == [tmp_path / expected]


@pytest.mark.parametrize("lock_file_exists", [False, True])
def test_check_result_dir_lock_refuses_without_fcntl(
    monkeypatch, tmp_path, lock_file_exists
):
    monkeypatch.setitem(sys.modules, "fcntl", None)
    if lock_file_exists:
        (tmp_path / ".llm-preflight.run.lock").touch()

    with (
        pytest.raises(ValueError, match="Linux or macOS"),
        runner.benchmark_run_lock(tmp_path, create=False),
    ):
        pass


@pytest.mark.parametrize("save", [True, False])
def test_live_run_without_fcntl_exits_2_without_traceback(
    monkeypatch, tmp_path, capsys, save
):
    monkeypatch.setitem(sys.modules, "fcntl", None)
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps(init_command.starter_config()))
    output_dir = tmp_path / "out"
    argv = ["llm-preflight", str(config), "--output-dir", str(output_dir)]
    monkeypatch.setattr(sys, "argv", argv + ([] if save else ["--no-save"]))

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    err = capsys.readouterr().err
    assert exc_info.value.code == 2
    assert "Linux or macOS" in err
    assert "Traceback" not in err
    assert err.splitlines()[0].startswith("llm-preflight: error: file locking needs")
    assert not output_dir.exists()


@pytest.mark.parametrize("extra", [["--dry-run"], ["--no-save"]])
@pytest.mark.parametrize("pattern", ["(", "a{4294967296}"])
def test_main_rejects_invalid_validation_regex_before_requests(
    monkeypatch, tmp_path, capsys, extra, pattern
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "x",
                "models": [{"provider": "mock", "model": "m", "response": "{}"}],
                "repetitions": 1,
                "warmups": 0,
                "validation": {"regex": pattern},
            }
        )
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--no-env-file", *extra]
    )

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "validation.regex is not a valid regex" in err
    assert "Traceback" not in err


_LIST_SHAPES = [
    (
        (
            '"tools":[{"name":"t","description":"d","parameters":{"type":"object",'
            '"properties":{"a":{"type":["string","null"]}}}}],'
        ),
        "tools[0].parameters.properties.a.type must be a supported JSON Schema type",
    ),
    (
        (
            '"validation":{"json_object":true},'
            '"validation_fixtures":[{"name":"x","response":"{}","expect":["pass"]}],'
        ),
        "validation_fixtures[0].expect must be pass or fail",
    ),
]


@pytest.mark.parametrize(("fragment", "message"), _LIST_SHAPES)
def test_contract_check_reports_a_list_valued_field_as_a_config_error(
    monkeypatch, tmp_path, capsys, fragment, message
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"p",'
        + fragment
        + '"models":[{"provider":"mock","model":"local","response":"{}"}]}'
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--contract-check"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert message in capsys.readouterr().err


def _write_named_entries_config(tmp_path, models, **settings):
    path = tmp_path / "benchmark.json"
    path.write_text(
        json.dumps({"prompt": "hi", "models": models, "warmups": 0, **settings})
    )
    return path


SAME_MODEL_ROUTES = [
    {"provider": "mock", "model": "same-id", "name": "route-a", "response": "ok"},
    {"provider": "mock", "model": "same-id", "name": "route-b", "response": "ok"},
]


def _main_output(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *map(str, argv)])
    try:
        cli.main()
    except SystemExit as exc:
        # A mock-only run exits 3: it gives no live-provider evidence.
        assert exc.code in (0, 3)
    return capsys.readouterr().out


def test_dry_run_and_run_agree_on_named_entries_sharing_a_model(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.chdir(tmp_path)
    single = _write_named_entries_config(tmp_path, SAME_MODEL_ROUTES[:1])
    assert "Models: mock:same-id\n" in _main_output(
        monkeypatch, capsys, single, "--dry-run"
    )

    config = _write_named_entries_config(tmp_path, SAME_MODEL_ROUTES, repetitions=1)
    plan_text = _main_output(monkeypatch, capsys, config, "--dry-run")
    plan = json.loads(_main_output(monkeypatch, capsys, config, "--dry-run", "--json"))
    _main_output(monkeypatch, capsys, config, "--json")
    (result_path,) = (tmp_path / "results").glob("*.json")
    result = json.loads(result_path.read_text())

    assert "Models: mock:same-id (route-a), mock:same-id (route-b)" in plan_text
    assert plan["requests"] == 2
    assert [model["name"] for model in plan["models"]] == ["route-a", "route-b"]
    assert [model["name"] for model in result["models"]] == ["route-a", "route-b"]
    assert all(model["summary"]["requests"] > 0 for model in result["models"])


@pytest.mark.parametrize(
    "models",
    [
        [
            {"provider": "mock", "model": "x", "base_url": "https://a.test"},
            {"provider": "mock", "model": "x", "base_url": "https://b.test"},
        ],
        [{"provider": "mock", "model": "x"}, {"provider": "mock", "model": "x"}],
        [
            {"provider": "mock", "model": "x"},
            {"provider": "mock", "model": "x", "name": "x"},
        ],
    ],
)
@pytest.mark.parametrize("mode", [["--dry-run"], ["--doctor"], []])
def test_entries_sharing_provider_model_and_name_are_refused(
    monkeypatch, tmp_path, capsys, models, mode
):
    config = _write_named_entries_config(tmp_path, models)
    monkeypatch.chdir(tmp_path)
    built = []
    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda model, _timeout: built.append(model),
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), *mode])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert err.count("error:") == 1
    assert "models[0] and models[1] share provider 'mock', model 'x'" in err
    assert built == []
    assert not (tmp_path / "results").exists()


def test_an_alias_listed_twice_is_refused(monkeypatch, tmp_path, capsys):
    path = tmp_path / "benchmark.json"
    path.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "aliases": {"fast": {"provider": "mock", "model": "x"}},
                "models": ["fast", "fast"],
            }
        )
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(path), "--dry-run"])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    assert "models[0] and models[1] share" in capsys.readouterr().err


def test_an_environment_overlay_that_brings_in_a_duplicate_is_refused(
    monkeypatch, tmp_path, capsys
):
    config = _write_named_entries_config(
        tmp_path,
        [{"provider": "mock", "model": "x"}],
        environments={"ci": {"models": [{"provider": "mock", "model": "x"}] * 2}},
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--env", "ci", "--dry-run"]
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    assert "share provider" in capsys.readouterr().err


def test_discovery_row_repeating_config_row_is_skipped_with_warning(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        "llm_preflight.catalog.discover_models",
        lambda source, *_: [{"provider": "mock", "model": "same-id", "response": "ok"}],
    )
    config = _write_named_entries_config(
        tmp_path,
        SAME_MODEL_ROUTES[:1],
        discovery=[{"provider": "openai", "limit": 1}],
        repetitions=1,
    )
    monkeypatch.chdir(tmp_path)

    plan = json.loads(_main_output(monkeypatch, capsys, config, "--dry-run", "--json"))
    text = _main_output(monkeypatch, capsys, config, "--dry-run")
    _main_output(monkeypatch, capsys, config, "--json")
    (result_path,) = (tmp_path / "results").glob("*.json")
    result = json.loads(result_path.read_text())

    assert [model["name"] for model in plan["models"]] == ["route-a"]
    for warnings in (plan["configuration_warnings"], result["configuration_warnings"]):
        assert [w["code"] for w in warnings] == ["discovery_duplicate"]
        assert "route-a" in warnings[0]["message"]
    assert "Configuration warnings:" in text
    assert "mock/same-id: discovery returned a model that is already planned" in text


def _passing_entry(model, name, base_url):
    return {
        "provider": "mock",
        "model": model,
        "name": name,
        "base_url": base_url,
        "summary": {"requests": 1, "failed": 0},
        "samples": [{"valid_output": True}],
    }


def _shared_entries_result(tmp_path):
    path = tmp_path / "result.json"
    path.write_text(
        json.dumps(
            {
                "decision": {"state": "pass"},
                "models": [
                    _passing_entry("same-id", "route-a", "https://api.public.test/v1"),
                    _passing_entry("same-id", "route-b", "https://gateway.test/v1"),
                    _passing_entry("solo", "solo", "https://api.public.test/v1"),
                ],
            }
        )
    )
    return path


def _changed_since_run(monkeypatch, tmp_path, *extra):
    config = tmp_path / "benchmark.json"
    config.write_text(_OWNER_CACHED_ONLY_JSON)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--json", *extra]
    )
    cli.main()


@pytest.mark.parametrize("dangling", [False, True])
def test_init_env_example_refuses_a_symbolic_link(
    monkeypatch, tmp_path, capsys, dangling
):
    workspace = tmp_path / "init1"
    workspace.mkdir()
    target = tmp_path / "envex-target"
    if not dangling:
        target.write_text("keep\n")
    (workspace / ".env.example").symlink_to(target)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "init",
            str(workspace / "b.json"),
            "--template",
            "provider",
            "--provider",
            "openai",
            "--model",
            "gpt-4.1-mini",
            "--api-key-env",
            "OPENAI_API_KEY",
            "--write-env-example",
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "symbolic link" in err
    assert ".env.example" in err
    assert not (workspace / "b.json").exists()
    assert (target.read_text() == "keep\n") if not dangling else not target.exists()


def test_write_env_example_refuses_links_and_keeps_an_existing_file(tmp_path):
    live_target = tmp_path / "live-target"
    live_target.write_text("keep\n")
    live = tmp_path / "live-link"
    live.symlink_to(live_target)
    dangling_target = tmp_path / "dangling-target"
    dangling = tmp_path / "dangling-link"
    dangling.symlink_to(dangling_target)
    regular = tmp_path / ".env.example"
    regular.write_text("EXISTING=1\n")

    for path, reason in (
        (live, "is a symbolic link"),
        (dangling, "is a symbolic link"),
        (regular, "already exists"),
    ):
        with pytest.raises(ValueError, match=f"{re.escape(str(path))} {reason}"):
            init_command._write_env_example(path, "OPENAI_API_KEY")

    assert live_target.read_text() == "keep\n"
    assert not dangling_target.exists()
    assert regular.read_text() == "EXISTING=1\n"
    assert dangling.is_symlink()


def _cli(monkeypatch, *argv):
    """Run the CLI and return its exit code."""
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code
    return 0


def _provider_init(monkeypatch, config, model="gpt-test"):
    return _cli(
        monkeypatch,
        "init",
        str(config),
        "--template",
        "provider",
        "--provider",
        "openai",
        "--model",
        model,
        "--api-key-env",
        "OPENAI_API_KEY",
    )


def test_provider_starter_passes_its_printed_contract_check(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "live.json"
    assert _provider_init(monkeypatch, config) == 0
    out = capsys.readouterr().out
    steps = [line for line in out.splitlines() if line.startswith(("Next:", "Then:"))]
    assert [shlex.split(step)[-1] for step in steps] == [
        "--contract-check",
        "--doctor",
        "--dry-run",
    ]

    assert _cli(monkeypatch, str(config), "--contract-check", "--no-env-file") == 0
    assert "Contract check: ok" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("row", "replacement_row", "warning"),
    [
        (
            {"status": "retired", "replacement": "new-model"},
            {"status": "active"},
            "Warning: openai:old-model is retired 2026-10-23, replacement new-model\n",
        ),
        (
            {"status": "deprecated", "replacement": "new-model"},
            {"status": "active"},
            "Warning: openai:old-model is retiring 2027-01-14, replacement new-model\n",
        ),
        (
            {"status": "retired"},
            None,
            (
                "Warning: openai:old-model is retired 2026-10-23, "
                "no single replacement recorded\n"
            ),
        ),
        (
            {"status": "retired", "replacement": "new-model"},
            {"status": "retired"},
            (
                "Warning: openai:old-model is retired 2026-10-23, replacement new-model; "
                "new-model is itself retired\n"
            ),
        ),
        ({"status": "active"}, None, ""),
        (None, None, ""),
    ],
    ids=[
        "retired",
        "retiring",
        "none-named",
        "replacement-retired",
        "active",
        "unknown",
    ],
)
def test_init_warns_for_a_retired_model_and_names_the_replacement(
    monkeypatch, tmp_path, capsys, row, replacement_row, warning
):
    def complete(model_row):
        dates = {"retired": "2026-10-23", "deprecated": "2027-01-14"}
        dated = {"as_of": "2026-11-19", "source_url": "https://example.test/d"}
        if model_row["status"] in dates:
            dated["retirement_date"] = dates[model_row["status"]]
        return {**dated, **model_row}

    table = {}
    if row:
        table["openai", "old-model"] = complete(row)
    if replacement_row:
        table["openai", "new-model"] = complete(replacement_row)
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", table)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 11, 20))
    config = tmp_path / "live.json"

    assert _provider_init(monkeypatch, config, "old-model") == 0

    assert capsys.readouterr().err == warning
    assert json.loads(config.read_text())["models"][0]["model"] == "old-model"


def _without_a_terminal(monkeypatch, text=""):
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))


def test_contract_check_text_prints_why_a_fixture_failed(monkeypatch, tmp_path, capsys):
    config = tmp_path / "routing.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "Label it.",
                "models": [{"provider": "mock", "model": "local"}],
                "validation": {"allowed_values": ["billing", "technical"]},
                "validation_fixtures": [
                    {"name": "model-reply", "response": "sales", "expect": "pass"},
                    {"name": "control", "response": "billing", "expect": "fail"},
                ],
            }
        )
    )

    assert _cli(monkeypatch, str(config), "--contract-check", "--no-env-file") == 1

    out = capsys.readouterr().out
    assert (
        "- fail: fixture model-reply expected pass, got fail: allowed_values: "
        'response was not an allowed value; response "sales"\n'
    ) in out
    assert (
        "- fail: fixture control expected fail, got pass: "
        "the validator accepted the response\n"
    ) in out


def test_audit_source_counts_agree_in_summary_footer_coverage_and_exit_line(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "c.yaml").write_text(
        "model: gpt-5.4-mini\nb_model: zeta-1\nc_model: zeta-2\n"
        "d_model: ${NAME}\ne_model: local\n"
    )

    lines = _audit_text(monkeypatch, capsys, tmp_path, "--ci")

    assert "3 model references" in lines[0] and "3 unknown" in lines[0]
    assert lines[1] == (
        "Exit 0 (--ci): no referenced model has a retirement finding in the "
        "snapshot; 3 references have no snapshot row and are not verified; "
        "1 runtime-built reference is not verified."
    )
    assert lines[3] == (
        "Coverage: 3 model references found, 3 unknown, 1 runtime-built, 1 skipped."
    )
    assert lines[-1] == (
        "Unknown (no data): 3 references, 2 also without a bundled price "
        "— use --all to list them."
    )

    lines = _audit_text(monkeypatch, capsys, tmp_path, "--all")

    assert lines[lines.index("Runtime-built:") + 1] == "    c.yaml:4"
    assert lines[lines.index("Skipped:") + 1] == "    c.yaml:5"


def test_audit_source_lists_active_unpriced_ids_on_their_own_line(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "app.py").write_text('a = "gpt-new"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[-1] == (
        "Pricing unknown, no retirement finding: 1 reference to 1 model ID "
        "— use --all to list them."
    )


def test_audit_source_newly_found_retired_id_exits_1(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "c.yaml").write_text("DEFAULT_MODEL: gpt-gone\n")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 1


def test_audit_source_runtime_built_and_skipped_keep_exit_0(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "c.yaml").write_text("model: ${NAME}\nfallback_model: local\n")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    cli.main()

    assert "Decision: none" in capsys.readouterr().out


_SHAPE_MODEL = {"provider": "mock", "model": "m"}
_SHAPE_CONFIG = {"prompt": "hi", "models": [_SHAPE_MODEL]}
_SHAPE_RETRY = {"retry": {"max_attempts": []}}
_WRONG_CONFIG = {
    "discovery: 1": {**_SHAPE_CONFIG, "discovery": 1},
    "provider list": {**_SHAPE_CONFIG, "models": [{**_SHAPE_MODEL, "provider": []}]},
    "alias provider list": {
        "prompt": "hi",
        "models": ["a"],
        "aliases": {"a": {**_SHAPE_MODEL, "provider": ["x"]}},
    },
    "discovery provider list": {
        "prompt": "hi",
        "discovery": [{"provider": ["openai"], "limit": 1}],
    },
    "timeout_seconds list": {**_SHAPE_CONFIG, "timeout_seconds": [1]},
    "max_attempts list": {**_SHAPE_CONFIG, "request": _SHAPE_RETRY},
    "prompt max_attempts list": {
        "models": [_SHAPE_MODEL],
        "prompts": [{"name": "p", "prompt": "hi", "request": _SHAPE_RETRY}],
    },
}
_CONFIG_COMMANDS = {
    "run": ["config.json", "--no-save"],
    "dry run": ["config.json", "--dry-run"],
    "pricing-refresh": ["pricing-refresh", "config.json", "--offline"],
}


_FOUNDRY_NUMERIC = {"provider": "foundry", "model": 1}
_FOUNDRY_PRICE_COMMANDS = ("pricing-refresh",)


def _wrong_shape_cases():
    for shape, config in _WRONG_CONFIG.items():
        for command, argv in _CONFIG_COMMANDS.items():
            files = {"config.json": config}
            yield pytest.param(argv, files, id=f"{command}-{shape}")
    for command, provider in (
        ("run", "openai"),
        ("run", "foundry"),
        ("dry run", "mock"),
        ("doctor", "mock"),
    ):
        numeric = {"provider": provider, "model": 1}
        files = {"config.json": {**_SHAPE_CONFIG, "models": [numeric]}}
        argv = _CONFIG_COMMANDS.get(command, ["config.json", "--doctor"])
        yield pytest.param(argv, files, id=f"{command}-{provider}-number model")
    files = {"config.json": {**_SHAPE_CONFIG, "models": [_FOUNDRY_NUMERIC]}}
    for command, argv in (
        ("pricing-check", ["config.json", "--pricing-check"]),
        ("catalog flag", ["config.json", "--catalog"]),
        *((name, _CONFIG_COMMANDS[name]) for name in _FOUNDRY_PRICE_COMMANDS),
    ):
        yield pytest.param(argv, files, id=f"{command}-foundry-number model")


@pytest.mark.parametrize(("argv", "files"), _wrong_shape_cases())
def test_wrong_shape_exits_2(monkeypatch, tmp_path, capsys, argv, files):
    monkeypatch.chdir(tmp_path)
    for name, content in files.items():
        (tmp_path / name).write_text(json.dumps(content), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 2
    assert "error:" in capsys.readouterr().err


def test_replay_obeys_the_limits_of_the_recorded_environment(
    tmp_path, monkeypatch, capsys
):
    sent = _capture_requests(monkeypatch, tmp_path)
    model = {"provider": "openai", "model": "gpt-4.1"}
    recorded = {"prompt": "hi", "models": [model]}
    source_path = tmp_path / "benchmark.json"
    source_path.write_text(
        json.dumps({**recorded, "environments": {"ci": {"max_requests": 1}}})
    )
    result = _crafted_result(
        tmp_path,
        source_config=recorded,
        models=[model],
        selection={"environment": "ci"},
        source_config_path=str(source_path),
    )
    argv = ["--replay", str(result), "--no-env-file", "--no-save"]

    code, captured = _run_main(monkeypatch, capsys, *argv)

    assert code == 2
    assert "max_requests 1" in captured.err
    assert sent == []


def test_contract_check_refuses_a_migration_check(tmp_path, monkeypatch, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text(_BENCH)

    code, captured = _run_main(
        monkeypatch, capsys, str(config), "--contract-check", "--migration-check"
    )

    assert code == 2
    assert "--contract-check cannot be combined with" in captured.err


def test_dry_run_takes_the_tests_from_the_config_profiles(
    tmp_path, monkeypatch, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "models": [{"provider": "mock", "model": "local"}],
                "prompts": [{"name": "ask", "prompt": "Reply ok."}],
                "profiles": ["ask"],
            }
        )
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--dry-run"])

    cli.main()

    assert "Tests: ask" in capsys.readouterr().out


def _deep_json(path, depth=200_000):
    path.write_text("[" * depth + "]" * depth)
    return str(path)


@pytest.mark.parametrize(
    "argv",
    [
        ["{deep}"],
        ["{deep}", "--dry-run"],
        ["{ok}", "--baseline", "{deep}"],
        ["{ok}", "--baseline={deep}"],
        ["--diff", "{deep}", "{deep}"],
        ["--replay", "{deep}"],
        ["report", "{deep}"],
        ["attest", "{deep}"],
        ["pricing-refresh", "{deep}"],
    ],
)
def test_too_deep_json_error_names_the_file(tmp_path, monkeypatch, capsys, argv):
    deep = _deep_json(tmp_path / "deep.json")
    ok = tmp_path / "ok.json"
    ok.write_text(_BENCH)
    argv = [part.format(deep=deep, ok=ok) for part in argv]

    code, captured = _run_main(monkeypatch, capsys, *argv)

    assert code == 2
    assert f"error: {deep} is nested too deeply\n" in captured.err


def test_too_deep_recorded_source_config_is_named(tmp_path, monkeypatch, capsys):
    deep = _deep_json(tmp_path.resolve() / "deep.json")
    result = tmp_path / "result.json"
    result.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source_config_path": deep,
                "results": [],
                "models": [],
            }
        )
    )

    code, captured = _run_main(monkeypatch, capsys, "--replay", str(result))

    assert code == 2
    assert f"error: {deep} is nested too deeply\n" in captured.err


@pytest.mark.parametrize(
    ("flag", "named"),
    [
        ("--trust-result-routes", True),
        ("--trust", True),
        (None, False),
    ],
)
def test_too_deep_relative_source_config_is_named_only_with_trust(
    tmp_path, monkeypatch, capsys, flag, named
):
    monkeypatch.chdir(tmp_path)
    _deep_json(tmp_path / "deep.json")
    Path("result.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source_config_path": "deep.json",
                "results": [],
                "models": [],
            }
        )
    )
    argv = ["--replay", "result.json", *([flag] if flag else [])]

    code, captured = _run_main(monkeypatch, capsys, *argv)

    assert code == 2
    assert ("error: deep.json is nested too deeply\n" in captured.err) is named
    assert cli._too_deep_file(argv) == ("deep.json" if named else None)


def test_verify_names_a_record_nested_too_deeply(tmp_path, monkeypatch, capsys):
    record = _deep_json(tmp_path / "deep.preflight.json", depth=100)

    code, captured = _run_main(monkeypatch, capsys, "verify", record)

    assert code == 2
    assert f"error: {record}: the record is nested more than" in captured.err


ONE_PASSING_MODEL = {
    "models": [
        {"name": "m", "summary": {"success_rate": 1.0, "valid_output_rate": 1.0}}
    ]
}


@pytest.mark.parametrize(
    "after", [{"models": []}, ONE_PASSING_MODEL], ids=["empty", "model"]
)
@pytest.mark.parametrize("flags", [(), ("--json",)], ids=["text", "json"])
def test_diff_ci_fails_when_no_model_is_in_both(
    tmp_path, monkeypatch, capsys, flags, after
):
    empty = tmp_path / "empty.json"
    empty.write_text('{"models": []}')
    current = tmp_path / "current.json"
    current.write_text(json.dumps(after))
    arguments = ("--diff", str(empty), str(current), *flags)

    code, captured = _run_main(monkeypatch, capsys, *arguments, "--ci")

    assert code == 1
    line = "" if flags else "Warning: "
    assert f"{line}nothing was compared: no model is in both results" in captured.out
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *arguments])
    cli.main()


def _passing_stream(monkeypatch, tmp_path):
    """A fake provider whose every reply is `ok`; returns the bodies sent."""
    bodies = []
    event = {
        "choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1},
    }
    stream = ("data: " + json.dumps(event) + "\n\ndata: [DONE]\n").encode()

    def opener(request, timeout):
        bodies.append(request.data.decode())
        return io.BytesIO(stream)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MISTRAL_API_KEY", "fake-mistral-key-for-test")
    monkeypatch.setattr("llm_preflight.transport.open_public_url", opener)
    monkeypatch.setattr("llm_preflight.client.require_http_url", lambda *a, **k: None)
    return bodies


_MASKABLE = "Use token sk-" + "a1B2c3D4" * 4
_AS_MASKED = "Use token [REDACTED]"


def _two_prompts(first, second, profiles):
    """A prompt written with the word, then one that is masked into the same text."""
    prompts = [
        {"name": first, "prompt": _AS_MASKED},
        {"name": second, "prompt": _MASKABLE},
    ]
    return {"prompt": None, "prompts": prompts, "profiles": profiles}


def _masked_schema(nested=False):
    """A schema whose property name the saved result masks."""
    schema = {"type": "object", "properties": {"token": {"type": "string"}}}
    if nested:
        schema = {"type": "array", "items": schema}
    return {"json_schema": schema}


_REPLAY_BASE = {
    "prompt": "Reply with ok",
    "validation": {"exact": "ok"},
    "models": [
        {
            "provider": "mistral",
            "model": "mistral-small-latest",
            "input_cost_per_million": 1,
            "output_cost_per_million": 1,
        }
    ],
    "max_requests": 12,
}


def _saved_replay(monkeypatch, tmp_path, capsys, overrides, flags=()):
    """Run a config for real and return the path of the result it saved.

    An override of `None` drops the key.
    """
    config = tmp_path / "benchmark.json"
    merged = {**_REPLAY_BASE, **overrides}
    config.write_text(json.dumps({k: v for k, v in merged.items() if v is not None}))
    out = tmp_path / "out"
    argv = [str(config), "--no-env-file", "--output-dir", str(out), *flags]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    with contextlib.suppress(SystemExit):  # a failed validation still saves
        cli.main()
    capsys.readouterr()
    (saved,) = out.glob("*.json")
    return saved


@pytest.mark.parametrize(
    ("overrides", "place", "mode"),
    [
        ({"prompt": _MASKABLE}, "prompt", []),
        ({"request": {"system_prompt": _MASKABLE}}, "request.system_prompt", []),
        (
            {"request": {"system_prompt": _MASKABLE}},
            "request.system_prompt",
            ["--dry-run"],
        ),
        (
            {"request": {"provider_options": {"metadata": {"token": "blue"}}}},
            "provider_options.metadata.token",
            [],
        ),
        (
            {
                "request": {
                    "provider_options": {"metadata": {"name": {"token": "blue"}}}
                }
            },
            "provider_options.metadata.name.token",
            [],
        ),
        (
            {"request": {"provider_options": {"metadata": {_MASKABLE: "blue"}}}},
            "provider_options.metadata.",
            [],
        ),
        (
            {
                "prompt": None,
                "prompts": [{"name": "a", "prompt": _MASKABLE}],
                "profiles": ["a"],
            },
            "prompts[0].prompt",
            [],
        ),
        ({"validation": {"contains": _MASKABLE}}, "validation.contains", []),
        # Masked text that reads like a prompt written with the word.
        (
            {"prompt": _AS_MASKED, "request": {"system_prompt": _MASKABLE}},
            "request.system_prompt",
            [],
        ),
        (_two_prompts("a", "b", ["a", "b"]), "prompts[1].prompt", []),
        (
            {
                "prompt": _AS_MASKED,
                "prompts": [{"name": "config-prompt", "prompt": _MASKABLE}],
            },
            "prompts[0].prompt",
            ["--prompt", "config-prompt"],
        ),
        (
            {"validation": _masked_schema()},
            "in validation.json_schema.properties.token,",
            [],
        ),
        (
            {"validation": _masked_schema(nested=True)},
            "in validation.json_schema.items.properties.token,",
            [],
        ),
        (
            {
                "prompt": None,
                "prompts": [
                    {"name": "a", "prompt": "x", "validation": _masked_schema()}
                ],
                "profiles": ["a"],
            },
            "in prompts[0].validation.json_schema.properties.token,",
            [],
        ),
        (
            {"validation": _masked_schema()},
            "in validation.json_schema.properties.token,",
            ["--dry-run"],
        ),
    ],
)
def test_replay_refuses_masked_text_and_sends_nothing(
    tmp_path, monkeypatch, capsys, overrides, place, mode
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    result = _saved_replay(monkeypatch, tmp_path, capsys, overrides)
    bodies.clear()
    loaded = []
    monkeypatch.setattr(
        "llm_preflight.env.load_env_file", lambda path: loaded.append(path)
    )
    (tmp_path / ".env.production").write_text("A=1\n")

    code, captured = _run_main(
        monkeypatch, capsys, "--replay", str(result), "--no-save", *mode
    )

    assert code == 2
    assert "result holds [REDACTED] in " in captured.err
    assert place in captured.err
    assert bodies == []
    assert loaded == []


def test_replay_env_refuses_masked_text_only_in_the_chosen_environment(
    tmp_path, monkeypatch, capsys
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    environments = {"ci": {"request": {"system_prompt": _MASKABLE}}, "dev": {}}
    result = _saved_replay(
        monkeypatch, tmp_path, capsys, {"environments": environments}
    )
    bodies.clear()
    argv = ["--replay", str(result), "--no-env-file", "--no-save"]

    code, captured = _run_main(monkeypatch, capsys, *argv, "--env", "ci")

    assert code == 2
    assert "system_prompt" in captured.err
    assert bodies == []

    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv, "--env", "dev"])
    cli.main()

    assert bodies


def test_replay_env_refuses_a_masked_schema_only_in_the_chosen_environment(
    tmp_path, monkeypatch, capsys
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    environments = {"ci": {"validation": _masked_schema()}, "dev": {}}
    result = _saved_replay(
        monkeypatch, tmp_path, capsys, {"environments": environments}
    )
    bodies.clear()
    argv = ["--replay", str(result), "--no-env-file", "--no-save"]

    code, captured = _run_main(monkeypatch, capsys, *argv, "--env", "ci")

    assert code == 2
    assert "in validation.json_schema.properties.token," in captured.err
    assert bodies == []

    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv, "--env", "dev"])
    cli.main()

    assert bodies


def test_replay_env_refuses_a_masked_model_behind_an_alias(
    tmp_path, monkeypatch, capsys
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    model = {**_REPLAY_BASE["models"][0], "model": "sk-" + "a1B2c3D4" * 4}
    overrides = {
        "aliases": {"masked": model},
        "environments": {"ci": {"models": ["masked"]}},
    }
    result = _saved_replay(monkeypatch, tmp_path, capsys, overrides)
    bodies.clear()

    code, captured = _run_main(
        monkeypatch,
        capsys,
        "--replay",
        str(result),
        "--env",
        "ci",
        "--no-env-file",
        "--no-save",
    )

    assert code == 2
    assert "result holds [REDACTED] in models[0].model," in captured.err
    assert bodies == []


_WRITTEN = "Replace names by [REDACTED], then reply with ok"


@pytest.mark.parametrize(
    ("overrides", "flags"),
    [
        ({"prompt": _WRITTEN}, []),
        (
            {
                "prompt": None,
                "prompts": [{"name": "a", "prompt": _WRITTEN}],
                "profiles": ["a"],
            },
            [],
        ),
        ({"prompts": [{"name": "a", "prompt": _WRITTEN}]}, ["--prompt", "a"]),
    ],
)
def test_replay_sends_a_prompt_that_holds_the_word_as_written(
    tmp_path, monkeypatch, capsys, overrides, flags
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    result = _saved_replay(monkeypatch, tmp_path, capsys, overrides, flags)
    bodies.clear()
    argv = ["--replay", str(result), "--no-env-file", "--no-save"]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])

    cli.main()

    assert _WRITTEN in bodies[0]


def test_replay_refuses_a_prompt_that_holds_the_word_and_a_masked_key(
    tmp_path, monkeypatch, capsys
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    result = _saved_replay(
        monkeypatch, tmp_path, capsys, {"prompt": f"{_WRITTEN}. {_MASKABLE}"}
    )
    bodies.clear()

    code, captured = _run_main(
        monkeypatch, capsys, "--replay", str(result), "--no-env-file"
    )

    assert code == 2
    assert "in prompt," in captured.err
    assert bodies == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": _MASKABLE},
        {"approvals": [{"note": _MASKABLE}], "removals": [{"note": _MASKABLE}]},
        {"prompts": [{"name": "a", "prompt": "x", "description": _MASKABLE}]},
        {
            "prompt": None,
            "prompts": [{"name": "sk-SK", "prompt": "Reply with ok"}],
            "profiles": ["sk-SK"],
            "models": [
                {
                    "provider": "mistral",
                    "model": "mistral-small-latest",
                    "input_cost_per_million": 1,
                    "output_cost_per_million": 1,
                    "name": _MASKABLE,
                    "headers": {"X-Team": "blue"},
                }
            ],
        },
    ],
)
def test_replay_ignores_masked_names_and_headers(
    tmp_path, monkeypatch, capsys, overrides
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    result = _saved_replay(monkeypatch, tmp_path, capsys, overrides)
    assert "[REDACTED]" in result.read_text()
    bodies.clear()
    argv = ["--replay", str(result), "--no-env-file", "--no-save"]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])

    cli.main()

    assert bodies


def test_replay_ignores_the_masked_name_of_a_prompt_run(tmp_path, monkeypatch, capsys):
    bodies = _passing_stream(monkeypatch, tmp_path)
    name = "sk-greeting"
    overrides = {"prompts": [{"name": name, "prompt": "Reply with ok"}]}
    result = _saved_replay(monkeypatch, tmp_path, capsys, overrides, ["--prompt", name])
    assert json.loads(result.read_text())["source_config"]["prompt_name"] == (
        "[REDACTED]"
    )
    bodies.clear()
    argv = ["--replay", str(result), "--no-env-file", "--no-save"]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])

    cli.main()

    assert bodies


_TESTS_PROMPTS = [
    {"name": name, "prompt": f"Say ok, {name}"} for name in ("zeta", "alpha", "beta")
]
_TESTS_FLAGS = ["--tests", "zeta,alpha"]
_SENT_TESTS = ["Say ok, zeta", "Say ok, alpha"]


def _sent_prompts(bodies):
    return [json.loads(body)["messages"][-1]["content"] for body in bodies]


def _saved_tests_run(monkeypatch, tmp_path, capsys, overrides, flags=()):
    """A fake provider and the saved result of a run with `--tests zeta,alpha`."""
    bodies = _passing_stream(monkeypatch, tmp_path)
    overrides = {"prompts": _TESTS_PROMPTS, "warmups": 0, **overrides}
    result = _saved_replay(
        monkeypatch, tmp_path, capsys, overrides, [*_TESTS_FLAGS, *flags]
    )
    bodies.clear()
    return bodies, result


def _replay(monkeypatch, result, *flags):
    argv = ["--replay", str(result), "--no-env-file", *flags]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    cli.main()


def _edit_result(result, edit):
    saved = json.loads(result.read_text())
    edit(saved)
    result.write_text(json.dumps(saved))


@pytest.mark.parametrize(
    ("overrides", "flags"),
    [
        ({}, []),
        ({"profiles": ["beta"]}, []),
        ({"prompt": None}, []),
        ({"environments": {"s": {"profiles": ["beta"]}}}, ["--env", "s"]),
    ],
    ids=["prompt", "profiles", "only-prompts", "environment"],
)
def test_replay_repeats_the_tests_of_the_saved_run(
    tmp_path, monkeypatch, capsys, overrides, flags
):
    bodies, result = _saved_tests_run(monkeypatch, tmp_path, capsys, overrides, flags)
    out = tmp_path / "replayed"

    _replay(monkeypatch, result, "--output-dir", str(out))

    assert _sent_prompts(bodies) == _SENT_TESTS
    (again,) = out.glob("*.json")
    assert json.loads(again.read_text())["selection"]["tests"] == "alpha,zeta"


def test_replay_dry_run_plans_the_tests_of_the_saved_run(tmp_path, monkeypatch, capsys):
    bodies, result = _saved_tests_run(monkeypatch, tmp_path, capsys, {})

    _replay(monkeypatch, result, "--dry-run", "--json")

    plan = json.loads(capsys.readouterr().out)
    assert plan["tests"] == ["zeta", "alpha"]
    assert bodies == []


def test_replay_repeats_the_tests_under_an_env_with_its_own_profiles(
    tmp_path, monkeypatch, capsys
):
    overrides = {"environments": {"s": {"profiles": ["beta"]}}}
    bodies, result = _saved_tests_run(monkeypatch, tmp_path, capsys, overrides)

    _replay(monkeypatch, result, "--env", "s", "--no-save")

    assert _sent_prompts(bodies) == _SENT_TESTS


def test_replay_repeats_the_tests_of_a_result_without_a_selection(
    tmp_path, monkeypatch, capsys
):
    bodies, result = _saved_tests_run(monkeypatch, tmp_path, capsys, {})
    _edit_result(result, lambda saved: saved.pop("selection"))

    _replay(monkeypatch, result, "--no-save")

    assert _sent_prompts(bodies) == _SENT_TESTS


@pytest.mark.parametrize(
    ("flags", "sent"),
    [
        (["--tests", "beta"], ["Say ok, beta"]),
        (["--prompt", "beta"], ["Say ok, beta"] * 5),
        (["--migration-check"], None),
    ],
    ids=["tests", "prompt", "migration-check"],
)
def test_replay_selection_flags_replace_the_saved_tests(
    tmp_path, monkeypatch, capsys, flags, sent
):
    bodies, result = _saved_tests_run(monkeypatch, tmp_path, capsys, {})

    with contextlib.suppress(SystemExit):  # the fake reply fails built-in checks
        _replay(monkeypatch, result, "--no-save", *flags)

    prompts = _sent_prompts(bodies)
    assert prompts
    if sent is None:
        assert not set(prompts) & set(_SENT_TESTS)
    else:
        assert prompts == sent


@pytest.mark.parametrize(
    ("flag", "message"),
    [
        ("--prompt", "--prompt needs a prompt name"),
        ("--env", "--env needs an environment name"),
    ],
)
def test_replay_refuses_an_empty_prompt_or_env_flag(
    tmp_path, monkeypatch, capsys, flag, message
):
    bodies, result = _saved_tests_run(monkeypatch, tmp_path, capsys, {})

    with pytest.raises(SystemExit) as raised:
        _replay(monkeypatch, result, "--no-save", flag, "")

    assert raised.value.code == 2
    assert message in capsys.readouterr().err
    assert bodies == []


@pytest.mark.parametrize(
    "mode", ["--contract-check", "--doctor", "--pricing-check", "--catalog"]
)
def test_replay_mode_that_runs_no_tests_accepts_a_result_that_does_not_name_them(
    tmp_path, monkeypatch, capsys, mode
):
    fixtures = [
        {"name": "right", "response": "ok", "expect": "pass"},
        {"name": "wrong", "response": "no", "expect": "fail"},
    ]
    bodies, result = _saved_tests_run(
        monkeypatch, tmp_path, capsys, {"validation_fixtures": fixtures}
    )
    _edit_result(result, lambda saved: saved["settings"].pop("profiles"))

    _replay(monkeypatch, result, mode)

    assert capsys.readouterr().out
    assert bodies == []


@pytest.mark.parametrize(
    "names",
    [None, [], "zeta", ["zeta", ""], ["zeta", 1]],
    ids=["missing", "empty", "text", "blank-name", "number"],
)
@pytest.mark.parametrize("mode", [[], ["--dry-run"]], ids=["run", "dry-run"])
def test_replay_refuses_a_result_that_does_not_name_its_tests(
    tmp_path, monkeypatch, capsys, names, mode
):
    bodies, result = _saved_tests_run(monkeypatch, tmp_path, capsys, {})

    def edit(saved):
        if names is None:
            del saved["settings"]["profiles"]
        else:
            saved["settings"]["profiles"] = names

    _edit_result(result, edit)

    code, captured = _run_main(
        monkeypatch, capsys, "--replay", str(result), "--no-env-file", *mode
    )

    assert code == 2
    assert "add --tests" in captured.err
    assert bodies == []


def test_replay_of_a_tests_run_still_allows_contract_check(
    tmp_path, monkeypatch, capsys
):
    fixtures = [
        {"name": "right", "response": "ok", "expect": "pass"},
        {"name": "wrong", "response": "no", "expect": "fail"},
    ]
    bodies, result = _saved_tests_run(
        monkeypatch, tmp_path, capsys, {"validation_fixtures": fixtures}
    )

    _replay(monkeypatch, result, "--contract-check", "--json")

    assert json.loads(capsys.readouterr().out)["ok"]
    assert bodies == []


def test_replay_without_saved_tests_keeps_the_env_profiles(
    tmp_path, monkeypatch, capsys
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    overrides = {
        "prompts": _TESTS_PROMPTS,
        "warmups": 0,
        "profiles": ["alpha"],
        "environments": {"s": {"profiles": ["beta"]}},
    }
    result = _saved_replay(monkeypatch, tmp_path, capsys, overrides)
    bodies.clear()

    _replay(monkeypatch, result, "--env", "s", "--no-save")

    assert _sent_prompts(bodies) == ["Say ok, beta"]


@pytest.mark.usefixtures("own_results")
@pytest.mark.parametrize("state", ["pass", "inconclusive"])
@pytest.mark.parametrize("ci", [True, False], ids=["ci", "no-ci"])
def test_decision_line_names_the_exit_code_of_a_failed_baseline(
    tmp_path, monkeypatch, capsys, state, ci
):
    config = tmp_path / "benchmark.json"
    config.write_text(_BENCH)
    baseline = tmp_path / "baseline.json"
    baseline.write_text('{"models": [{"name": "gone", "summary": {}}]}')
    if state == "pass":
        monkeypatch.setattr("llm_preflight.decision._blocking_warnings", lambda *_: [])
    flags = ["--ci"] if ci else []

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(config),
            "--no-env-file",
            "--no-save",
            "--baseline",
            str(baseline),
            *flags,
        ],
    )

    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code

    own = 0 if state == "pass" else 3
    expected = (
        f"Decision: {state}; baseline comparison: fail (exit 1)"
        if ci
        else f"Decision: {state} (exit {own})"
    )
    assert expected in capsys.readouterr().out
    assert code == (1 if ci else own)


@pytest.mark.parametrize(
    "route", [{}, {"base_url": "https://api.example.com/v1"}], ids=["bare", "base_url"]
)
def test_dry_run_and_doctor_refuse_an_unknown_provider(
    tmp_path, monkeypatch, capsys, route
):
    config = tmp_path / "benchmark.json"
    model = {"provider": "opnai", "model": "m", **route}
    config.write_text(json.dumps({"prompt": "hi", "models": [model]}))
    sent = []
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url", lambda *a, **k: sent.append(1)
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: sent.append(1))
    commands = [
        ([str(config), "--dry-run"], 2),
        ([str(config), "--doctor"], 1),
    ]
    if not route:
        commands.append((["--quick", "hi", "--models", "opnai:m", "--doctor"], 1))

    for argv, expected in commands:
        code, captured = _run_main(monkeypatch, capsys, *argv, "--no-env-file")

        assert code == expected, argv
        assert "unsupported provider 'opnai'" in captured.out + captured.err
    assert sent == []


def _selectable_config(tmp_path):
    path = tmp_path / "bench mark.json"
    path.write_text(
        json.dumps(
            {
                "name": "b",
                "prompts": [
                    {"name": "first one", "prompt": "Reply OK."},
                    {"name": "second", "prompt": "Reply OK twice."},
                    {"name": "-short", "prompt": "Reply OK once."},
                ],
                "environments": {
                    "prod env": {"repetitions": 2},
                    "-e": {"repetitions": 2},
                },
                "models": [{"provider": "openai", "model": "gpt-5.6-luna"}],
            }
        ),
        encoding="utf-8",
    )
    return path


def _failed_result(path, **selection):
    recorded = {
        "prompt": None,
        "tests": None,
        "environment": None,
        "migration_check": False,
        "smoke": False,
        **selection,
    }
    return {
        "source_config_path": str(path) if path else None,
        "selection": recorded,
        "models": [
            {
                "name": "m",
                "summary": {"requests": 1, "failed": 0, "valid_output_rate": 0},
                "samples": [{"valid_output": False}],
            }
        ],
    }


@pytest.mark.parametrize(
    "selection",
    [
        {"prompt": "first one"},
        {"tests": "first one,second"},
        {"prompt": "second", "environment": "prod env"},
        {"migration_check": True},
        {"prompt": "second", "smoke": True},
        {"prompt": "-short"},
        {"tests": "-short,second"},
        {"prompt": "second", "environment": "-e"},
    ],
    ids=[
        "prompt",
        "tests",
        "env",
        "migration-check",
        "smoke",
        "hyphen-prompt",
        "hyphen-tests",
        "hyphen-env",
    ],
)
def test_safe_next_command_repeats_the_selection(
    selection, monkeypatch, tmp_path, capsys
):
    path = _selectable_config(tmp_path)
    result = _failed_result(path, **selection)
    command = shlex.split(build_decision(result)["safe_next_command"])
    monkeypatch.setattr(sys, "argv", command)

    cli.main()

    assert json.loads(capsys.readouterr().out)["requests"] > 0


@pytest.mark.parametrize(
    "name",
    ["sk-SECRETVALUE123", "[REDACTED]"],
    ids=["fresh-result", "saved-result"],
)
def test_safe_next_command_with_a_masked_name_uses_doctor(name, tmp_path):
    path = _selectable_config(tmp_path)

    command = build_decision(_failed_result(path, prompt=name))["safe_next_command"]

    assert command == f"llm-preflight {shlex.quote(str(path))} --doctor --json"


@pytest.mark.parametrize("path", ["/w/bench.json", None], ids=["path", "no-path"])
def test_safe_next_command_without_a_selection_is_unchanged(path):
    expected = f"llm-preflight {path or 'CONFIG'} --dry-run --json"
    result = _failed_result(path)
    assert build_decision(result)["safe_next_command"] == expected
    del result["selection"]
    assert build_decision(result)["safe_next_command"] == expected


def test_run_with_oversized_token_count_exits_3(tmp_path, monkeypatch, capsys):
    events = [
        {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 10**400, "completion_tokens": 2}},
    ]
    stream = [f"data: {json.dumps(event)}\n".encode() for event in events]
    _capture_requests(monkeypatch, tmp_path)
    monkeypatch.setenv(_OWN_KEY_MODEL["api_key_env"], "test")
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url",
        lambda request, timeout: io.BytesIO(b"".join(stream) + b"data: [DONE]\n"),
    )
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "Reply with ok.",
                "validation": {"max_chars": 500},
                "models": [
                    {
                        **_OWN_KEY_MODEL,
                        "base_url": _OWN_ROUTE,
                        "input_cost_per_million": 1,
                        "output_cost_per_million": 2,
                    }
                ],
                "repetitions": 1,
                "warmups": 0,
            }
        )
    )

    code, captured = _run_main(monkeypatch, capsys, str(config))

    assert code == 3
    assert "Traceback" not in captured.err
    (saved,) = (tmp_path / "results").glob("*.json")
    result = json.loads(saved.read_text())
    assert result["models"][0]["summary"]["estimated_cost_usd"] is None


def test_pricing_refresh_write_saves_tiers_and_the_config_loads(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"ok","models":[{"provider":"openrouter","model":"vendor/long"}]}'
    )
    listing = {
        "data": [
            {
                "id": "vendor/long",
                "pricing": {
                    "prompt": "0.000001",
                    "completion": "0.000002",
                    "overrides": [{"min_prompt_tokens": 100, "prompt": "0.000003"}],
                },
            }
        ]
    }
    monkeypatch.setattr("llm_preflight.catalog._get_json", lambda *a, **k: listing)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "pricing-refresh", str(config), "--write"]
    )

    cli.main()

    (model,) = load_config(config)["models"]
    assert [tier.get("up_to_input_tokens") for tier in model["pricing_tiers"]] == [
        100,
        None,
    ]
    assert model["pricing_metadata"]["prompt_sizes"] == "all"
    assert "prices by prompt size or hour changed" in capsys.readouterr().out


def test_pricing_refresh_write_saves_the_dearest_hour_and_the_config_loads(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"ok","models":[{"provider":"openrouter","model":"vendor/long"}]}'
    )
    cheap = {"prompt": "0.000001", "completion": "0.000002"}
    hours = [
        {"utc_start": 0, "utc_end": 1200, **cheap},
        {"utc_start": 1200, "utc_end": 0, "prompt": "0.000003", "completion": "0"},
    ]
    listing = {
        "data": [{"id": "vendor/long", "pricing": {**cheap, "overrides": hours}}]
    }
    monkeypatch.setattr("llm_preflight.catalog._get_json", lambda *a, **k: listing)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "pricing-refresh", str(config), "--write"]
    )

    cli.main()

    (model,) = load_config(config)["models"]
    assert model["input_cost_per_million"] == pytest.approx(3)
    assert model["output_cost_per_million"] == pytest.approx(2)
    assert len(model["pricing_tiers"]) == 1
    assert "prices by prompt size or hour changed" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("model_id", "listed", "saved"),
    [("openai/long", "0.000004", 4), ("google/gemini-x", "0.000000375", 1.375)],
)
def test_pricing_refresh_write_saves_the_write_rate_and_the_config_loads(
    model_id, listed, saved, monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    row = {
        "provider": "openrouter",
        "model": model_id,
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
        "pricing_metadata": {"source": "live catalog"},
    }
    config.write_text(json.dumps({"prompt": "ok", "models": [row]}))
    pricing = {
        "prompt": "0.000001",
        "completion": "0.000002",
        "input_cache_write": listed,
    }
    listing = {"data": [{"id": model_id, "pricing": pricing}]}
    monkeypatch.setattr("llm_preflight.catalog._get_json", lambda *a, **k: listing)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "pricing-refresh", str(config), "--write"]
    )

    cli.main()

    (model,) = load_config(config)["models"]
    assert model["cache_write_input_cost_per_million"] == pytest.approx(saved)
    assert "cache-write price changed" in capsys.readouterr().out


def test_run_refuses_a_non_text_model(monkeypatch, tmp_path, capsys, own_results):
    config = tmp_path / "benchmark.json"
    models = [{"provider": "mock", "model": "jev-1", "response": "ok"}]
    config.write_text(json.dumps({"prompt": "hi", "models": models}))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--no-save"])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 2
    assert (
        "typed-decision and other non-text catalogue types are incompatible "
        "with the text smoke adapter: mock:jev-1"
    ) in capsys.readouterr().err


def _dry_run_output(monkeypatch, tmp_path, *flags, model=None, **extra):
    config = {
        "prompt": "hi",
        "repetitions": 1,
        "warmups": 0,
        "request": {"provider_options": {"service_tier": "flex"}},
        "models": [
            model
            or {
                "provider": "openai_compatible",
                "model": "priced-model",
                "base_url": "https://llm.example.test/v1",
                "input_cost_per_million": 1,
                "output_cost_per_million": 1,
            }
        ],
        **extra,
    }
    (tmp_path / "benchmark.json").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv",
        ["llm-preflight", "benchmark.json", "--dry-run", "--no-env-file", *flags],
    )
    cli.main()


def _cost_line(output):
    (line,) = [x for x in output.splitlines() if x.startswith("Cost:")]
    return line


def test_dry_run_names_the_setting_that_makes_the_cost_unknown(
    monkeypatch, tmp_path, capsys
):
    _dry_run_output(monkeypatch, tmp_path)

    assert _cost_line(capsys.readouterr().out) == (
        "Cost: unavailable; the cost is unknown because of "
        "request.provider_options.service_tier"
    )


def test_dry_run_json_carries_the_unknown_cost_reason(monkeypatch, tmp_path, capsys):
    _dry_run_output(monkeypatch, tmp_path, "--json")

    plan = json.loads(capsys.readouterr().out)
    assert plan["unknown_cost_reason"] == (
        "the cost is unknown because of request.provider_options.service_tier"
    )


def test_dry_run_with_a_cost_limit_gives_the_reason_once(monkeypatch, tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_:
        _dry_run_output(monkeypatch, tmp_path, max_estimated_cost_usd=1)

    output = capsys.readouterr().out
    assert exit_.value.code == 2
    assert _cost_line(output) == "Cost: unavailable"
    assert output.count("the cost is unknown because of") == 1


def test_dry_run_without_a_price_names_no_setting(monkeypatch, tmp_path, capsys):
    model = {
        "provider": "openai_compatible",
        "model": "unpriced-model",
        "base_url": "https://llm.example.test/v1",
    }

    _dry_run_output(monkeypatch, tmp_path, model=model, request={})
    text = capsys.readouterr().out
    _dry_run_output(monkeypatch, tmp_path, "--json", model=model, request={})

    assert _cost_line(text) == "Cost: unavailable"
    assert "unknown_cost_reason" not in json.loads(capsys.readouterr().out)


def test_dry_run_with_a_known_cost_has_no_reason(monkeypatch, tmp_path, capsys):
    _dry_run_output(monkeypatch, tmp_path, request={})
    text = capsys.readouterr().out
    _dry_run_output(monkeypatch, tmp_path, "--json", request={})

    assert _cost_line(text).startswith("Cost: $")
    assert "unknown" not in _cost_line(text)
    assert "unknown_cost_reason" not in json.loads(capsys.readouterr().out)


_PIXEL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (1).to_bytes(4, "big") * 2 + bytes(9)
)
_IMAGE_REQUEST = {"input_images": [{"path": "receipt.png", "mime_type": "image/png"}]}
_IMAGE_PROMPTS = [{"name": "read", "prompt": "Read this.", "request": _IMAGE_REQUEST}]


def _image_config(where):
    """A mock config with images in a prompt, or only under the `ci` environment."""
    config = {
        "prompt": "Read this.",
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
        "repetitions": 1,
        "warmups": 0,
    }
    scoped = {
        "prompts": {"prompts": _IMAGE_PROMPTS, "profiles": "read"},
        "request": {"request": _IMAGE_REQUEST},
    }
    kind = where.removeprefix("env-")
    if where == kind:
        return {**config, **scoped[kind]}
    if kind == "prompts":
        config["profiles"] = "read"
        config["prompts"] = [{"name": "read", "prompt": "Read this."}]
        overlay = {"prompts": _IMAGE_PROMPTS}
    else:
        overlay = scoped[kind]
    return {**config, "environments": {"ci": overlay}}


@pytest.mark.parametrize(
    ("where", "ran_with_env"),
    [
        ("prompts", False),
        ("env-request", True),
        ("env-request", False),
        ("env-prompts", True),
        ("env-prompts", False),
    ],
)
def test_replay_reads_images_from_the_source_config_folder(
    tmp_path, monkeypatch, capsys, where, ran_with_env
):
    project = tmp_path / "project"
    project.mkdir()
    (project / "receipt.png").write_bytes(_PIXEL_PNG)
    config = project / "benchmark.json"
    config.write_text(json.dumps(_image_config(where)))
    flags = ["--env", "ci"] if where.startswith("env-") else []
    monkeypatch.chdir(tmp_path)
    # A run on the mock provider alone is inconclusive: exit 3.
    run_flags = flags if ran_with_env else []
    code, _ = _run_main(
        monkeypatch, capsys, str(config), "--output-dir", "ran", *run_flags
    )
    assert code == 3
    (result,) = (tmp_path / "ran").glob("*.json")
    argv = ["--replay", str(result), "--output-dir", "again", *flags]

    code, captured = _run_main(monkeypatch, capsys, *argv)

    assert code == 3, captured.err
    (again,) = (tmp_path / "again").glob("*.json")
    (model,) = json.loads(again.read_text())["models"]
    assert model["summary"]["successful"] == model["summary"]["requests"] > 0


def _crafted_image_result(tmp_path, where, **extra):
    model = {"provider": "mock", "model": "local", "response": "ok"}
    source = {**_image_config(where), "models": [model]}
    source.update(extra.pop("saved", {}))
    return _crafted_result(tmp_path, source_config=source, models=[model], **extra)


@pytest.mark.parametrize("where", ["request", "prompts", "env-request"])
def test_replay_never_uses_a_config_dir_saved_in_the_result(
    tmp_path, monkeypatch, capsys, where
):
    chosen, project = tmp_path / "chosen", tmp_path / "project"
    chosen.mkdir()
    project.mkdir()
    (chosen / "receipt.png").write_bytes(_PIXEL_PNG)
    result = _crafted_image_result(
        tmp_path,
        where,
        saved={"_config_dir": str(chosen)},
        source_config_path=str(project / "benchmark.json"),
    )
    flags = ["--env", "ci"] if where.startswith("env-") else []

    code, captured = _run_main(
        monkeypatch, capsys, "--replay", str(result), "--dry-run", *flags
    )

    assert code == 2
    assert "does not exist or is not a file" in captured.err


@pytest.mark.parametrize("path", [None, r"\\collector.example\share\benchmark.json"])
@pytest.mark.parametrize("where", ["prompts", "env-request", "env-prompts"])
def test_replay_refuses_images_in_any_scope_without_a_local_source_path(
    tmp_path, monkeypatch, capsys, where, path
):
    result = _crafted_image_result(
        tmp_path,
        where,
        saved={"_config_dir": str(tmp_path)},
        **({} if path is None else {"source_config_path": path}),
    )
    (tmp_path / "receipt.png").write_bytes(_PIXEL_PNG)
    flags = ["--env", "ci"] if where.startswith("env-") else []

    code, captured = _run_main(
        monkeypatch, capsys, "--replay", str(result), "--dry-run", *flags
    )

    assert code == 2
    assert "requires the recorded source config path" in captured.err


def test_replay_ignores_images_of_an_unselected_environment(
    tmp_path, monkeypatch, capsys
):
    result = _crafted_image_result(tmp_path, "env-request")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--replay", str(result), "--dry-run"]
    )

    cli.main()

    assert "error" not in capsys.readouterr().err


_UNDERSCORE_SCHEMA = {
    "type": "object",
    "properties": {"_id": {"type": "string"}},
    "required": ["_id"],
    "additionalProperties": False,
}


def _underscore_overrides():
    request = {
        "system_prompt": [{"type": "text", "text": "Be brief.", "_id": "a"}],
        "provider_options": {"mistral": {"metadata": {"_id": "b"}}},
    }
    return {
        "validation": {"json_schema": _UNDERSCORE_SCHEMA},
        "tools": [{"name": "t", "description": "d", "parameters": _UNDERSCORE_SCHEMA}],
        "request": request,
    }


_UNDERSCORE_PROMPT = {
    "name": "a",
    "prompt": "Reply with ok",
    "validation": {"json_schema": _UNDERSCORE_SCHEMA},
}


@pytest.mark.parametrize(
    ("overrides", "flags"),
    [({}, ()), ({"prompts": [_UNDERSCORE_PROMPT]}, ("--tests", "a"))],
)
def test_replay_sends_the_same_request_and_contract(
    tmp_path, monkeypatch, capsys, overrides, flags
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    merged = {**_underscore_overrides(), **overrides}
    saved = _saved_replay(monkeypatch, tmp_path, capsys, merged, flags)
    sent = list(bodies)
    bodies.clear()
    again = tmp_path / "again"
    # A replay takes the test selection from the command line, as the run did.
    argv = ["--replay", str(saved), "--no-env-file", "--output-dir", str(again), *flags]

    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    with contextlib.suppress(SystemExit):  # the reply fails the schema both times
        cli.main()

    assert sent
    assert bodies == sent
    (replayed,) = again.glob("*.json")
    first, second = (
        json.loads(path.read_text())["provenance"] for path in (saved, replayed)
    )
    assert second["contract_sha256"] == first["contract_sha256"]
    assert [row["request_sha256"] for row in second["prompts"]] == [
        row["request_sha256"] for row in first["prompts"]
    ]


def test_replay_keeps_a_header_named_with_an_underscore(tmp_path, monkeypatch, capsys):
    _passing_stream(monkeypatch, tmp_path)
    fake = sys.modules["llm_preflight.transport"].open_public_url
    headers = []

    def opener(request, timeout):
        headers.append(dict(request.header_items()))
        return fake(request, timeout)

    monkeypatch.setattr("llm_preflight.transport.open_public_url", opener)
    model = {**_REPLAY_BASE["models"][0], "headers": {"_tag": "a", "X-Tag": "b"}}
    saved = _saved_replay(monkeypatch, tmp_path, capsys, {"models": [model]})
    sent = list(headers)
    headers.clear()

    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--replay", str(saved), "--no-save"]
    )
    cli.main()

    assert headers == sent
    assert "a" in headers[0].values()


def test_replay_refuses_a_masked_underscore_key(tmp_path, monkeypatch, capsys):
    bodies = _passing_stream(monkeypatch, tmp_path)
    request = {"provider_options": {"mistral": {"metadata": {"_token": "blue"}}}}
    saved = _saved_replay(monkeypatch, tmp_path, capsys, {"request": request})
    bodies.clear()

    code, captured = _run_main(monkeypatch, capsys, "--replay", str(saved), "--no-save")

    assert code == 2
    assert "provider_options.mistral.metadata._token" in captured.err
    assert bodies == []


def _selection_run(monkeypatch, tmp_path, *, replay=False):
    """A mock-only run's arguments and output directory, or those of its replay."""
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "models": [{"provider": "mock", "model": "local"}],
                "prompt": "Reply ok.",
                "prompts": [{"name": "ask", "prompt": "Reply ok."}],
                "profiles": ["ask"],
                "max_requests": 4,
            }
        )
    )
    output = tmp_path / "out"
    run = ["llm-preflight", str(config), "--output-dir", str(output)]
    if replay:
        monkeypatch.setattr(sys, "argv", run)
        with pytest.raises(SystemExit) as saving:
            cli.main()
        # A mock-only run is inconclusive; it still saves its result.
        assert saving.value.code == 3
        [saved] = output.glob("*.json")
        run = ["llm-preflight", "--replay", str(saved), "--output-dir", str(output)]
    return run, output


@pytest.mark.parametrize("value", ["", ",", " "])
@pytest.mark.parametrize("flags", [[], ["--dry-run"], ["--replay"], ["--doctor"]])
def test_empty_tests_value_is_refused_before_any_request(
    tmp_path, monkeypatch, capsys, flags, value
):
    replay = flags == ["--replay"]
    run, output = _selection_run(monkeypatch, tmp_path, replay=replay)
    if replay:
        flags = []
    before = sorted(output.glob("*"))
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", [*run, *flags, "--tests", value])

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 2
    captured = capsys.readouterr()
    assert "--tests needs at least one test name" in captured.err
    assert captured.out == ""
    assert sorted(output.glob("*")) == before


_EMPTY_NAME_REFUSALS = [
    ("--prompt", "--prompt needs a prompt name"),
    ("--env", "--env needs an environment name"),
]


@pytest.mark.parametrize(("flag", "message"), _EMPTY_NAME_REFUSALS)
@pytest.mark.parametrize(
    "flags",
    [
        [],
        ["--dry-run"],
        ["--replay"],
        ["--replay", "--dry-run"],
        ["--doctor"],
        ["--pricing-check"],
        ["--catalog"],
        ["--contract-check"],
        ["--audit-source", "."],
        ["--diff", "a.json", "b.json"],
        ["--change-plan"],
        ["--quick", "Reply ok."],
    ],
    ids=lambda flags: "".join(flags[:2]) or "run",
)
def test_empty_prompt_or_env_value_is_refused_before_any_request(
    tmp_path, monkeypatch, capsys, flags, flag, message
):
    replay = flags[:1] == ["--replay"]
    run, output = _selection_run(monkeypatch, tmp_path, replay=replay)
    if replay:
        flags = flags[1:]
    before = sorted(output.glob("*"))
    capsys.readouterr()

    monkeypatch.setattr(sys, "argv", [*run, *flags, flag, ""])
    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 2
    captured = capsys.readouterr()
    assert message in captured.err
    assert captured.out == ""
    assert sorted(output.glob("*")) == before


@pytest.mark.parametrize(("flag", "message"), _EMPTY_NAME_REFUSALS)
def test_empty_prompt_or_env_value_is_refused_before_the_config_is_read(
    tmp_path, monkeypatch, capsys, flag, message
):
    missing = str(tmp_path / "missing.json")

    code, captured = _run_main(monkeypatch, capsys, missing, flag, "")

    assert code == 2
    assert message in captured.err


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--prompt", "", "--tests", "ask"], "--prompt needs a prompt name"),
        (["--prompt", "", "--migration-check"], "--prompt needs a prompt name"),
    ],
    ids=["tests", "migration-check"],
)
def test_an_empty_name_is_named_before_a_conflict(monkeypatch, capsys, flags, message):
    code, captured = _run_main(monkeypatch, capsys, *flags)

    assert code == 2
    assert message in captured.err


@pytest.mark.parametrize(
    "settings,flags,setting",
    [
        ({"repetitions": 0, "warmups": 1}, [], "repetitions"),
        ({"repetitions": 0, "warmups": 0}, [], "repetitions"),
        (
            {"repetitions": 0, "prompts": [{"name": "one", "prompt": "hi"}]},
            ["--prompt", "one"],
            "repetitions",
        ),
        (
            {"suite_repetitions": 0},
            ["--tests", "quick-migration-check"],
            "suite_repetitions",
        ),
        (
            {"suite_repetitions": 0},
            ["--tests", "quick-migration-check,load"],
            "suite_repetitions",
        ),
    ],
)
def test_dry_run_refuses_a_config_with_no_measured_request(
    monkeypatch, tmp_path, capsys, settings, flags, setting
):
    config = _write_mock_config(tmp_path, **settings)

    code, captured = _run_main(
        monkeypatch, capsys, str(config), *flags, "--dry-run", "--json"
    )

    assert code == 2
    assert f"'{setting}' is 0" in captured.err
    assert "would get no measured request" in captured.err
    assert captured.out == ""


def test_dry_run_with_no_measured_request_writes_no_receipt(
    monkeypatch, tmp_path, capsys
):
    config = _write_mock_config(tmp_path, repetitions=0)
    receipt = tmp_path / "receipt.json"

    code, captured = _run_main(
        monkeypatch,
        capsys,
        str(config),
        "--dry-run",
        "--approval-receipt",
        str(receipt),
        "--approval-note",
        "reviewed",
        "--approval-expires",
        "2099-01-01T00:00:00Z",
    )

    assert code == 2
    assert "'repetitions' is 0" in captured.err
    assert not receipt.exists()


def test_dry_run_refuses_zero_measured_requests_before_discovery(
    monkeypatch, tmp_path, capsys
):
    config = _write_mock_config(tmp_path, repetitions=0)
    discovered = []
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda *a, **k: discovered.append(1) or [],
    )

    code, _ = _run_main(monkeypatch, capsys, str(config), "--dry-run")

    assert code == 2
    assert discovered == []


@pytest.mark.parametrize(
    "settings,flags,requests",
    [
        ({"suite_repetitions": 0}, ["--tests", "load"], 17),
        ({"repetitions": 0}, ["--tests", "load"], 17),
        ({"suite_repetitions": 0}, [], 6),
        ({"repetitions": 0}, ["--smoke"], 1),
    ],
)
def test_dry_run_plans_a_zero_count_no_selected_test_uses(
    monkeypatch, tmp_path, capsys, settings, flags, requests
):
    config = _write_mock_config(tmp_path, **settings)

    output = _run_cli(monkeypatch, capsys, str(config), *flags, "--dry-run", "--json")

    assert json.loads(output)["requests"] == requests
