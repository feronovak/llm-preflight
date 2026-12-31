import contextlib
import hashlib
import json
import os
import shlex
import subprocess
import sys
from datetime import date as _date
from pathlib import Path

import pytest
from cli_helpers import _BENCH, _cap_cli, _capped_config, _capture_requests, _run_main

from llm_preflight import cli, reporting, runner
from llm_preflight import plan as planning
from llm_preflight.commands import common
from llm_preflight.commands import init as init_command
from llm_preflight.commands import run as run_command
from llm_preflight.config import load_config
from llm_preflight.contracts import value_fingerprint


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


_STALE_CONFIG = {
    "prompt": "hi",
    "max_tokens": 16,
    "models": [{"provider": "openai", "model": "gpt-5.6-luna"}],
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


_BAD_RESULTS = {
    "missing": None,
    "schema-only": '{"schema_version":1}',
    "array": "[]",
    "invalid-json": "{nope",
    "config-as-result": _BENCH,
    "unnamed-models": '{"models":[{"summary":{}},{"summary":{}}]}',
    "type-corrupt": '{"models":[{"name":"a","summary":{"success_rate":"x"}}]}',
}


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
