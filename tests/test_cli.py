import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from llm_preflight import cli, reporting, retirements, runner
from llm_preflight import plan as planning
from llm_preflight.commands import canary as canary_commands
from llm_preflight.commands import common
from llm_preflight.commands import init as init_command
from llm_preflight.commands import run as run_command


def test_interactive_selection_accepts_providers_families_profiles_and_repetitions(
    monkeypatch,
):
    models = [
        {"provider": "openai", "model": "gpt-5.5"},
        {"provider": "openai", "model": "gpt-5.4-mini"},
        {"provider": "openrouter", "model": "qwen/qwen3.7-plus"},
        {"provider": "openrouter", "model": "deepseek/deepseek-v4-pro"},
    ]
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models", lambda config, **_: models
    )
    answers = iter(["openai,openrouter/qwen", "1,4", "2", "", "y"])

    selected = common.interactive_selection(
        {"prompt": "test", "models": models, "repetitions": 5},
        input_fn=lambda prompt: next(answers),
        output_fn=lambda text: None,
    )

    config, profiles = selected
    assert [model["model"] for model in config["models"]] == [
        "gpt-5.5",
        "gpt-5.4-mini",
        "qwen/qwen3.7-plus",
    ]
    assert config["discovery"] == []
    assert config["repetitions"] == 2
    assert config["suite_repetitions"] == 2
    assert profiles == "quick-migration-check,numeric-instruction-check"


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


def test_catalog_probe_uses_the_main_cli_environment_file_switches(
    monkeypatch, tmp_path
):
    config = tmp_path / "watch.json"
    config.write_text(
        '{"prompt":"Reply with ok",'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )
    loaded = []
    monkeypatch.setattr(
        common,
        "load_config_env_file",
        lambda config_path, args: loaded.append((config_path, args.no_env_file)),
    )

    catalog_commands.catalog_main(["probe", str(config), "--no-env-file"])

    assert loaded == [(config, True)]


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


def test_interactive_selection_can_cancel(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda config, **_: [{"provider": "openai", "model": "gpt-5.5"}],
    )
    answers = iter(["all", "", "", "", "n"])

    selected = common.interactive_selection(
        {"prompt": "test", "models": [{"model": "gpt-5.5"}]},
        input_fn=lambda prompt: next(answers),
        output_fn=lambda text: None,
    )

    assert selected is None


def test_interactive_all_selects_functional_tests_but_not_load(monkeypatch):
    models = [{"provider": "mock", "model": "local", "response": "ok"}]
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models", lambda config, **_: models
    )
    answers = iter(["all", "all", "", "4", "n"])
    output = []

    selected = common.interactive_selection(
        {"prompt": "test", "models": models},
        input_fn=lambda prompt: next(answers),
        output_fn=output.append,
    )

    assert selected is None
    assert any(
        "Tests: quick-migration-check, exact-routing-check, structured-output-check, numeric-instruction-check"
        in line
        for line in output
    )


def test_interactive_selection_recommends_agent_smoke(monkeypatch):
    models = [{"provider": "mock", "model": "local", "response": "ok"}]
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models", lambda config, **_: models
    )
    answers = iter(["all", "agent-smoke", "", "", "n"])
    prompts = []
    output = []

    selected = common.interactive_selection(
        {"prompt": "test", "models": models},
        input_fn=lambda prompt: (prompts.append(prompt), next(answers))[1],
        output_fn=output.append,
    )

    assert selected is None
    assert any("Recommended: agent-smoke" in line for line in output)
    assert any("numbers/names/agent-smoke/all" in prompt for prompt in prompts)


def test_interactive_selection_clears_screen_at_start(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda config, **_: [{"provider": "openai", "model": "gpt-5.5"}],
    )
    answers = iter(["all", "", "", "", "n"])
    cleared = []

    common.interactive_selection(
        {"prompt": "test", "models": [{"model": "gpt-5.5"}]},
        input_fn=lambda prompt: next(answers),
        output_fn=lambda text: None,
        clear_fn=lambda: cleared.append(True),
    )

    assert cleared == [True]


def test_interactive_selection_can_color_distinct_sections(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda config, **_: [{"provider": "openai", "model": "gpt-5.5"}],
    )
    output = []
    answers = iter(["all", "", "", "", "n"])

    common.interactive_selection(
        {"prompt": "test", "models": [{"model": "gpt-5.5"}]},
        input_fn=lambda prompt: next(answers),
        output_fn=output.append,
        color=True,
        clear_fn=lambda: None,
    )

    assert any("\x1b[" in line and "Models" in line for line in output)
    assert any("\x1b[" in line and "1." in line for line in output)
    assert any("\x1b[" in line and "Repetitions" in line for line in output)
    assert any("\x1b[" in line and "Cancelled." in line for line in output)


def test_interactive_selection_separates_repetitions_section(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda config, **_: [{"provider": "openai", "model": "gpt-5.5"}],
    )
    output = []
    answers = iter(["all", "", "", "", "n"])

    common.interactive_selection(
        {"prompt": "test", "models": [{"model": "gpt-5.5"}]},
        input_fn=lambda prompt: next(answers),
        output_fn=output.append,
        clear_fn=lambda: None,
    )

    assert "=== Repetitions ===" in output


def test_interactive_selection_lists_and_selects_named_custom_prompt(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda config, **_: [{"provider": "openai", "model": "gpt-5.5"}],
    )
    output = []
    answers = iter(["all", "csv-review", "", "", "y"])

    selected = common.interactive_selection(
        {
            "prompts": [
                {"name": "csv-review", "prompt": "Review this CSV"},
                {"name": "long-summary", "prompt": "Summarize this document"},
            ],
            "models": [{"model": "gpt-5.5"}],
        },
        input_fn=lambda prompt: next(answers),
        output_fn=output.append,
    )

    config, profiles = selected
    assert profiles == "csv-review"
    assert "prompt_name" not in config
    assert any("csv-review" in line for line in output)
    assert any("long-summary" in line for line in output)


def test_interactive_selection_numbers_custom_prompts_after_builtin_profiles(
    monkeypatch,
):
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda config, **_: [{"provider": "openai", "model": "gpt-5.5"}],
    )
    output = []
    answers = iter(["all", "1,11,12", "1", "", "y"])

    selected = common.interactive_selection(
        {
            "prompts": [
                {"name": "csv-review", "prompt": "Review this CSV"},
                {"name": "source-to-quiz", "prompt": "Make a quiz"},
            ],
            "models": [{"model": "gpt-5.5"}],
        },
        input_fn=lambda prompt: next(answers),
        output_fn=output.append,
    )

    config, profiles = selected
    assert profiles == "quick-migration-check,csv-review,source-to-quiz"
    assert config["repetitions"] == 1
    assert any("11. csv-review" in line for line in output)
    assert any("12. source-to-quiz" in line for line in output)


def test_main_selects_named_custom_prompt_non_interactively(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompts":[{"name":"csv-review","prompt":"Review this CSV"}],'
        '"models":[{"model":"fake"}]}'
    )
    captured_config = {}
    result = {"models": [{"summary": {"failed": 0}}]}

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


def test_main_allows_profiles_to_mix_builtin_and_custom_prompts(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompts":[{"name":"csv-review","prompt":"Review this CSV"}],'
        '"models":[{"model":"fake"}]}'
    )
    captured = {}
    result = {"models": [{"summary": {"failed": 0}}]}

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
        ["llm-preflight", str(config), "--profiles", "classification,csv-review"],
    )

    cli.main()

    assert captured["kwargs"]["profile_selector"] == "classification,csv-review"
    assert capsys.readouterr().out.strip() == "rendered"


def test_main_allows_tests_alias_for_profiles(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompts":[{"name":"csv-review","prompt":"Review this CSV"}],'
        '"models":[{"model":"fake"}]}'
    )
    captured = {}
    result = {"models": [{"summary": {"failed": 0}}]}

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


def test_main_rejects_profiles_and_tests_together(monkeypatch, tmp_path, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text('{"prompt":"hello","models":[{"model":"fake"}]}')
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(config),
            "--profiles",
            "chat-fast",
            "--tests",
            "reasoning",
        ],
    )

    try:
        cli.main()
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("expected parser error")

    assert "--profiles cannot be combined with --tests" in capsys.readouterr().err


def test_version_flag_prints_package_version(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--version"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 0
    from llm_preflight import __version__

    assert capsys.readouterr().out.strip() == f"llm-preflight {__version__}"


def test_help_lists_tests_before_profiles(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--help"])

    try:
        cli.main()
    except SystemExit as exc:
        assert exc.code == 0
    else:
        raise AssertionError("expected help to exit")

    output = capsys.readouterr().out
    assert output.index("--tests") < output.index("--profiles")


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
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--init", str(config_path)])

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
    assert f"Explore interactively: llm-preflight {config_path} --interactive" in output


def test_main_init_prints_module_commands_when_run_with_python_module(
    monkeypatch, tmp_path, capsys
):
    config_path = tmp_path / "first-benchmark.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [str(Path(cli.__file__)), "--init", str(config_path)],
    )

    cli.main()

    output = capsys.readouterr().out
    assert (
        f"Run the no-key demo: python3 -m llm_preflight {config_path} --no-save"
        in output
    )
    assert (
        f"Explore interactively: python3 -m llm_preflight {config_path} --interactive"
        in output
    )


def test_main_init_refuses_to_overwrite_a_config(monkeypatch, tmp_path, capsys):
    config_path = tmp_path / "benchmark.json"
    config_path.write_text('{"prompt":"keep this"}\n')
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--init", str(config_path)])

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
        f"{init_command.INSTRUCTION_BLOCK_START}\nsaved by 2.34.1\n{init_command.INSTRUCTION_BLOCK_END}\n"
    )
    check = ["llm-preflight", "init", "--agent-instructions", str(instructions)]
    monkeypatch.setattr(sys, "argv", [*check, "--check"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 1
    message = capsys.readouterr().err
    assert "Do not use --force" in message
    command = message.split("`")[1]
    arguments = shlex.split(command)
    refresh = arguments[arguments.index("init") :]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *refresh])
    cli.main()
    assert config.read_text() == "{}"
    assert "`models_data`" in instructions.read_text()
    assert "`bundled_status`" in instructions.read_text()
    (tmp_path / refresh[1]).unlink()
    monkeypatch.setattr(sys, "argv", [*check, "--check"])
    cli.main()
    assert "is current" in capsys.readouterr().out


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


def test_models_approve_refuses_an_inconclusive_result(monkeypatch, tmp_path, capsys):
    result_path = tmp_path / "result.json"
    approved = tmp_path / "approved.json"
    result_path.write_text(
        json.dumps(
            {
                "decision": {"state": "inconclusive"},
                "models": [
                    {
                        "provider": "mock",
                        "model": "local",
                        "summary": {"requests": 1, "failed": 0},
                        "samples": [{"valid_output": True}],
                    }
                ],
            }
        )
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "models",
            "approve",
            "mock:local",
            "--from",
            str(result_path),
            "--approved",
            str(approved),
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert not approved.exists()
    assert "inconclusive" in capsys.readouterr().err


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


def test_init_interactive_provider_setup_collects_config_and_env_reference(
    monkeypatch, tmp_path
):
    config_path = tmp_path / "with space" / "benchmark.json"
    answers = iter(
        [
            str(config_path),
            "openai",
            "gpt-test",
            "TEAM_OPENAI_KEY",
            "credentials/team.env",
        ]
    )
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "init", "--template", "provider", "--interactive"],
    )

    cli.main()

    config = json.loads(config_path.read_text())
    assert config["env_file"] == "credentials/team.env"
    assert config["models"][0]["api_key_env"] == "TEAM_OPENAI_KEY"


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
        lambda source: [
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
        lambda _source: pytest.fail("network discovery"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "pricing-refresh", str(config), "--offline", "--json"],
    )

    cli.main()

    assert json.loads(capsys.readouterr().out)["changes"] == []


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


def _openrouter_catalog(_source):
    return [
        {
            "provider": "openrouter",
            "model": "vendor/model",
            "input_cost_per_million": 1,
            "output_cost_per_million": 2,
        }
    ]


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


@pytest.mark.parametrize("aliases", ["[]", '{"old":"x"}'], ids=["list", "unused-bad"])
def test_pricing_refresh_ignores_unused_or_odd_aliases_for_inline_rows(
    monkeypatch, tmp_path, capsys, aliases
):
    rows = '"models":[{"provider":"openai_compatible","model":"m"}]'
    config = tmp_path / "inline.json"
    config.write_text(f'{{"prompt":"ok","aliases":{aliases},{rows}}}')

    _run_pricing_refresh(monkeypatch, str(config), "--offline")

    assert capsys.readouterr().out.strip() == "Pricing changes: 0"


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


def test_interactive_selection_shows_request_and_cost_estimate(monkeypatch):
    models = [
        {
            "provider": "openai",
            "model": "gpt-5.5",
            "input_cost_per_million": 1,
            "output_cost_per_million": 2,
        }
    ]
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models", lambda config, **_: models
    )
    output = []
    answers = iter(["all", "", "2", "", "n"])

    common.interactive_selection(
        {
            "prompt": "hello world",
            "models": models,
            "request": {"max_output_tokens": 10},
            "warmups": 0,
        },
        input_fn=lambda prompt: next(answers),
        output_fn=output.append,
    )

    assert any(
        "Requests: 2 nominal; up to 4 with 2 attempts" in line for line in output
    )
    assert any("$0.000044" in line for line in output)


def test_interactive_selection_explains_functional_tests_request_breakdown(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda config, **_: [{"provider": "openai", "model": "gpt-5.5"}],
    )
    output = []
    answers = iter(["all", "all", "1", "", "n"])

    common.interactive_selection(
        {"prompt": "test", "models": [{"model": "gpt-5.5"}], "warmups": 0},
        input_fn=lambda prompt: next(answers),
        output_fn=output.append,
    )

    assert any("quick-migration-check: 3" in line for line in output)
    assert not any("concurrency-health-check:" in line for line in output)
    assert any(
        "Requests: 18 nominal; up to 36 with 2 attempts" in line for line in output
    )
    breakdown_index = output.index("Request breakdown per model:")
    assert output[breakdown_index - 1] == ""


def test_interactive_selection_shows_colored_run_plan_and_status_meaning(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda config, **_: [{"provider": "openai", "model": "gpt-5.5"}],
    )
    output = []
    answers = iter(["all", "1", "1", "", "n"])

    common.interactive_selection(
        {"prompt": "test", "models": [{"model": "gpt-5.5"}], "warmups": 0},
        input_fn=lambda prompt: next(answers),
        output_fn=output.append,
        color=True,
        clear_fn=lambda: None,
    )

    assert any("\x1b[" in line and "=== Run Plan ===" in line for line in output)
    assert any(
        "API OK means the provider returned a response" in line for line in output
    )
    assert any(
        "TEST OK/FAIL means the evaluator accepted or rejected it" in line
        for line in output
    )
    assert any("Stop on:" in line and "any-fail" in line for line in output)


def test_interactive_selection_visually_separates_each_stage(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda config, **_: [{"provider": "mock", "model": "local"}],
    )
    output = []
    answers = iter(["all", "", "", "", "n"])

    common.interactive_selection(
        {"prompt": "test", "models": [{"model": "local"}]},
        input_fn=lambda prompt: next(answers),
        output_fn=output.append,
        clear_fn=lambda: None,
    )

    assert ["=== Models ===", "=== Tests ===", "=== Repetitions ==="] == [
        line
        for line in output
        if line in {"=== Models ===", "=== Tests ===", "=== Repetitions ==="}
    ]
    assert "=== Stop Mode ===" in output
    assert "=== Run Plan ===" in output


def test_interactive_selection_accepts_stop_mode(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda config, **_: [{"provider": "openai", "model": "gpt-5.5"}],
    )
    answers = iter(["all", "1", "1", "2", "y"])

    selected = common.interactive_selection(
        {"prompt": "test", "models": [{"model": "gpt-5.5"}], "warmups": 0},
        input_fn=lambda prompt: next(answers),
        output_fn=lambda text: None,
    )

    config, _ = selected
    assert config["stop_on"] == "api-error"


def test_interactive_selection_leaves_response_retention_to_the_config(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda config, **_: [{"provider": "openai", "model": "gpt-5.5"}],
    )
    answers = iter(["all", "", "", "", "y"])

    selected = common.interactive_selection(
        {"prompt": "test", "models": [{"model": "gpt-5.5"}]},
        input_fn=lambda prompt: next(answers),
        output_fn=lambda text: None,
    )

    config, _ = selected
    assert "save_responses" not in config


def test_interactive_progress_describes_model_request_status_tokens_and_cost():
    assert (
        run_command.format_progress_event(
            {
                "type": "model_start",
                "model_index": 2,
                "model_total": 4,
                "provider": "openrouter",
                "model": "qwen/latest",
                "request_total": 3,
            }
        )
        == "Model 2/4: openrouter — qwen/latest (3 requests)"
    )
    assert run_command.format_progress_event(
        {
            "type": "request_complete",
            "request_index": 1,
            "request_total": 3,
            "phase": "load/load-short@c5",
            "status": "error",
            "valid_output": False,
            "input_tokens": 12,
            "output_tokens": 0,
            "estimated_cost_usd": 0.000012,
            "error": "rate limited",
        }
    ) == (
        "  Request 1/3 [load/load-short@c5]: API FAIL (rate limited) | "
        "tokens in/out 12/0 | cost $0.000012"
    )
    assert run_command.format_progress_event(
        {
            "type": "request_complete",
            "request_index": 2,
            "request_total": 3,
            "phase": "reasoning/reason-sequence",
            "status": "ok",
            "valid_output": False,
            "evaluation_error": "numeric answer outside tolerance",
            "input_tokens": 39,
            "output_tokens": 95,
            "estimated_cost_usd": 0.000042,
        }
    ) == (
        "  Request 2/3 [reasoning/reason-sequence]: "
        "API OK / TEST FAIL (numeric answer outside tolerance) | "
        "tokens in/out 39/95 | cost $0.000042"
    )
    assert run_command.format_progress_event(
        {
            "type": "request_complete",
            "request_index": 3,
            "request_total": 3,
            "phase": "classification/class-billing",
            "status": "ok",
            "valid_output": True,
            "input_tokens": 33,
            "output_tokens": 1,
            "estimated_cost_usd": 0.000004,
        }
    ) == (
        "  Request 3/3 [classification/class-billing]: API OK / TEST OK | "
        "tokens in/out 33/1 | cost $0.000004"
    )
    assert run_command.format_progress_event(
        {
            "type": "request_complete",
            "request_index": 1,
            "request_total": 1,
            "phase": "source-to-quiz",
            "status": "error",
            "valid_output": False,
            "input_tokens": 12,
            "output_tokens": 4,
            "estimated_cost_usd": 0.000012,
            "error": "response did not match regex",
            "response_preview": "I cannot produce that shape.",
        }
    ).endswith(" | preview I cannot produce that shape.")


def test_interactive_progress_model_complete_separates_api_and_test_failures():
    assert run_command.format_progress_event(
        {
            "type": "model_complete",
            "requests": 28,
            "successful": 28,
            "failed": 0,
            "invalid_outputs": 4,
            "input_tokens": 592,
            "output_tokens": 113,
            "estimated_cost_usd": 0.000104,
        }
    ) == (
        "  Done: 28/28 API ok, 0 request errors, 4 invalid outputs | "
        "tokens in/out 592/113 | cost $0.000104"
    )


def test_catalog_output_does_not_expose_custom_headers():
    output = catalog_commands.catalog_output(
        [
            {
                "provider": "openai_compatible",
                "model": "private",
                "headers": {
                    "Authorization": "Bearer catalog-redaction-secret",
                    "X-API-Key": "catalog-redaction-secret",
                },
                "api_token": "catalog-redaction-secret",
            }
        ]
    )
    assert "headers" not in output[0]
    assert "catalog-redaction-secret" not in str(output)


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


def test_watch_new_initializes_then_reports_new_models(monkeypatch, tmp_path, capsys):
    config = tmp_path / "watch.json"
    config.write_text('{"prompt":"hello","models":[{"model":"old"}]}')
    snapshot = tmp_path / "snapshot.json"
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda value, **_: [{"provider": "openai", "model": "old"}],
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "watch-new",
            str(config),
            "--snapshot",
            str(snapshot),
            "--json",
        ],
    )
    cli.main()
    assert json.loads(capsys.readouterr().out)["initialized"] is True

    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda value, **_: [
            {"provider": "openai", "model": "old"},
            {"provider": "openai", "model": "new"},
        ],
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "watch-new",
            str(config),
            "--snapshot",
            str(snapshot),
            "--json",
        ],
    )
    cli.main()
    assert json.loads(capsys.readouterr().out)["diff"]["added"][0]["model"] == "new"


def test_first_watch_test_runs_discovered_models_and_bootstraps_snapshot(
    monkeypatch, tmp_path
):
    watch = tmp_path / "watch.json"
    watch.write_text('{"prompt":"hello","models":[{"model":"old"}]}')
    approved = tmp_path / "approved.json"
    approved.write_text('{"models": []}')
    snapshot = tmp_path / "snapshot.json"
    captured = []
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda _value, **_: [{"provider": "openai", "model": "new"}],
    )
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark",
        lambda config, **_kwargs: captured.append(config) or {"models": []},
    )
    monkeypatch.setattr(
        "llm_preflight.reporting.console_report", lambda _result: "done"
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "watch-new",
            str(watch),
            "--against",
            str(approved),
            "--snapshot",
            str(snapshot),
            "--test",
            "--no-save",
        ],
    )

    cli.main()

    assert captured[0]["models"] == [{"provider": "openai", "model": "new"}]
    assert json.loads(snapshot.read_text())["models"][0]["model"] == "new"


def test_catalog_refresh_uses_the_catalog_command_family(monkeypatch, tmp_path, capsys):
    config = tmp_path / "watch.json"
    config.write_text('{"prompt":"hello","models":[{"model":"old"}]}')
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda value, **_: [{"provider": "openai", "model": "old"}],
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "catalog", "refresh", str(config), "--json"]
    )

    cli.main()

    payload = json.loads(capsys.readouterr().out)
    assert payload["initialized"] is True
    assert payload["smoke_eligibility"]["summary"] == {
        "discovered": 1,
        "eligible": 0,
        "needs_review": 1,
    }


def test_catalog_refresh_terminal_summary_includes_smoke_eligibility():
    output = catalog_commands._format_catalog_watch(
        {
            "snapshot": "catalog.json",
            "models": 2,
            "categories": {"text-ready": 2},
            "initialized": True,
            "diff": None,
            "smoke_eligibility": {
                "summary": {"discovered": 2, "eligible": 1, "needs_review": 1}
            },
        }
    )

    assert "Smoke eligibility: 1 eligible; 1 needs review." in output


def test_catalog_init_creates_a_ready_local_workspace(monkeypatch, tmp_path):
    workspace = tmp_path / "benchmarks"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "catalog",
            "init",
            str(workspace),
            "--providers",
            "openai,anthropic",
        ],
    )

    cli.main()

    watch = json.loads((workspace / "watch.json").read_text())
    assert [item["provider"] for item in watch["discovery"]] == ["openai", "anthropic"]
    assert watch["max_estimated_cost_usd"] == 0.05
    assert json.loads((workspace / "approved.json").read_text()) == {
        "models": [],
        "approvals": [],
    }
    assert (workspace / ".env.production").read_text() == Path(
        ".env.example"
    ).read_text()


def test_catalog_probe_refuses_a_symlinked_ledger_before_any_request(
    monkeypatch, tmp_path
):
    config = tmp_path / "watch.json"
    config.write_text(
        '{"prompt":"Reply with ok",'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )
    real = tmp_path / "real.json"
    real.write_text('{"schema_version": 1, "probes": {}}')
    link = tmp_path / "ledger.json"
    link.symlink_to(real)
    candidate = {"provider": "mock", "model": "local", "catalog_type": "text-candidate"}
    monkeypatch.setattr(
        "llm_preflight.capability_ledger.apply_probe_evidence",
        lambda *_args: [candidate],
    )
    monkeypatch.setattr(
        "llm_preflight.catalog_probe.probe_model",
        lambda *_args: pytest.fail("no probe may be sent"),
    )
    monkeypatch.setattr(
        "builtins.input", lambda *_args: pytest.fail("no prompt may be shown")
    )

    with pytest.raises(ValueError, match="must not be a symbolic link"):
        catalog_commands.catalog_main(
            ["probe", str(config), "--no-env-file", "--ledger", str(link)]
        )

    assert link.is_symlink()
    assert real.read_text() == '{"schema_version": 1, "probes": {}}'


def test_catalog_probe_with_a_damaged_ledger_sends_no_request(monkeypatch, tmp_path):
    config = tmp_path / "watch.json"
    config.write_text(
        '{"prompt":"Reply with ok",'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )
    ledger = tmp_path / "ledger.json"
    ledger.write_text("{")
    candidate = {"provider": "mock", "model": "local", "catalog_type": "text-candidate"}
    monkeypatch.setattr(
        "llm_preflight.capability_ledger.apply_probe_evidence",
        lambda *_args: [candidate],
    )
    monkeypatch.setattr(common, "interactive_input", lambda *_args: "y")

    class Client:
        def accept_length_stop(self):
            pass

        def run(self, *_args, **_kwargs):
            pytest.fail("no probe may be sent")

    monkeypatch.setattr(
        "llm_preflight.catalog_probe.create_client", lambda *_: Client()
    )
    argv = ["probe", str(config), "--no-env-file", "--models", "all"]

    with pytest.raises(ValueError):
        catalog_commands.catalog_main([*argv, "--ledger", str(ledger)])

    assert ledger.read_text() == "{"


def test_catalog_init_refuses_a_symlinked_watch_file(monkeypatch, tmp_path, capsys):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    real = tmp_path / "real.json"
    real.write_text("keep")
    (workspace / "watch.json").symlink_to(real)

    with pytest.raises(SystemExit) as exc:
        _run_catalog_init(monkeypatch, workspace, "--replace")

    assert exc.value.code == 2
    assert "watch.json path must not be a symbolic link" in capsys.readouterr().err
    assert real.read_text() == "keep"


@pytest.mark.parametrize("others", [False, True])
@pytest.mark.parametrize("link", ["dangling", "live"])
def test_catalog_init_refuses_a_symlinked_gitignore_before_any_write(
    monkeypatch, tmp_path, capsys, link, others
):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    if others:
        (workspace / "mine.txt").write_text("x")
    target = tmp_path / "outside" / "gi-target"
    target.parent.mkdir()
    if link == "live":
        target.write_text("keep\n")
    (workspace / ".gitignore").symlink_to(os.path.relpath(target, workspace))

    with pytest.raises(SystemExit) as exc:
        _run_catalog_init(monkeypatch, workspace)

    assert exc.value.code == 2
    assert ".gitignore path must not be a symbolic link" in capsys.readouterr().err
    assert target.exists() == (link == "live")
    if link == "live":
        assert target.read_text() == "keep\n"
    assert not (workspace / "watch.json").exists()
    assert not (workspace / "approved.json").exists()


def _run_catalog_init(monkeypatch, workspace, *extra):
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "catalog", "init", str(workspace), "--providers", "openai"]
        + list(extra),
    )
    cli.main()


def test_catalog_init_workspace_is_git_ignored(monkeypatch, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    workspace = tmp_path / "bench"

    _run_catalog_init(monkeypatch, workspace)

    assert (workspace / ".gitignore").read_text() == "*\n"
    (workspace / "results" / "run.json").write_text("{}")
    for name in (".env.production", "results/run.json", "watch.json"):
        check = subprocess.run(
            ["git", "-C", str(tmp_path), "check-ignore", "-q", f"bench/{name}"],
            check=False,
        )
        assert check.returncode == 0, name


def test_catalog_init_creates_private_files_and_directories(monkeypatch, tmp_path):
    workspace = tmp_path / "bench"

    _run_catalog_init(monkeypatch, workspace)

    modes = {
        name: (workspace / name).stat().st_mode & 0o777
        for name in ("watch.json", "approved.json", ".env.production", "results", ".")
    }
    assert modes == {
        "watch.json": 0o600,
        "approved.json": 0o600,
        ".env.production": 0o600,
        "results": 0o700,
        ".": 0o700,
    }


def test_catalog_init_in_a_project_directory_ignores_only_workspace_files(
    monkeypatch, tmp_path
):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "app.py").write_text("code\n")
    (tmp_path / ".gitignore").write_text("build/\n")

    _run_catalog_init(monkeypatch, tmp_path)

    (tmp_path / "results" / "run.json").write_text("{}")
    ignored = {
        name: subprocess.run(
            ["git", "-C", str(tmp_path), "check-ignore", "-q", name], check=False
        ).returncode
        == 0
        for name in (
            "app.py",
            ".gitignore",
            "build/x",
            "watch.json",
            "approved.json",
            ".env.production",
            "results/run.json",
        )
    }
    assert ignored == {
        "app.py": False,
        ".gitignore": False,
        "build/x": True,
        "watch.json": True,
        "approved.json": True,
        ".env.production": True,
        "results/run.json": True,
    }


def test_catalog_init_replace_keeps_existing_key_file_and_gitignore(
    monkeypatch, tmp_path
):
    workspace = tmp_path / "bench"
    _run_catalog_init(monkeypatch, workspace)
    key_file = workspace / ".env.production"
    key_file.write_text("OPENAI_API_KEY=kept\n")
    key_file.chmod(0o640)
    (workspace / ".gitignore").write_text("custom\n")

    _run_catalog_init(monkeypatch, workspace, "--replace")

    assert key_file.read_text() == "OPENAI_API_KEY=kept\n"
    assert key_file.stat().st_mode & 0o777 == 0o640
    assert (workspace / ".gitignore").read_text() == "custom\n"
    assert (workspace / "watch.json").stat().st_mode & 0o777 == 0o600


def test_catalog_init_guides_new_users_to_all_providers_by_default(
    monkeypatch, tmp_path
):
    workspace = tmp_path / "benchmarks"
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "catalog", "init", str(workspace)]
    )

    cli.main()

    watch = json.loads((workspace / "watch.json").read_text())
    assert [item["provider"] for item in watch["discovery"]] == [
        "openai",
        "anthropic",
        "gemini",
        "xai",
        "openrouter",
        "deepseek",
        "qwen",
        "typesafe",
        "moonshot",
        "minimax",
        "mistral",
        "meta",
        "cohere",
    ]


def test_catalog_init_minimax_filter_covers_m3_and_m4(monkeypatch, tmp_path):
    workspace = tmp_path / "benchmarks"
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "catalog", "init", str(workspace)]
    )

    cli.main()

    watch = json.loads((workspace / "watch.json").read_text())
    (include,) = [
        item["include"] for item in watch["discovery"] if item["provider"] == "minimax"
    ]
    for model in (
        "MiniMax-M4",
        "MiniMax-M4-Highspeed",
        "MiniMax-M3",
        "MiniMax-M3.1-Flash",
    ):
        assert re.search(include, model), model
    assert not re.search(include, "MiniMax-M2.5")


def test_catalog_init_checks_an_existing_workspace_before_provider_setup(
    monkeypatch, tmp_path, capsys
):
    workspace = tmp_path / "benchmarks"
    workspace.mkdir()
    (workspace / "watch.json").write_text('{"name":"keep"}\n')
    answers = iter([""])
    prompts = []
    monkeypatch.setattr(
        "builtins.input", lambda prompt: prompts.append(prompt) or next(answers)
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "catalog", "init", str(workspace)]
    )

    cli.main()

    assert prompts == [
        "A catalog workspace already exists. Rewrite watch settings and keep approved models, keys, and results? [y/N]: "
    ]
    assert json.loads((workspace / "watch.json").read_text()) == {"name": "keep"}
    assert "Kept existing catalog workspace" in capsys.readouterr().out


def test_catalog_init_reuses_an_existing_parent_env_file(monkeypatch, tmp_path):
    parent_env = tmp_path / ".env.production"
    parent_env.write_text('OPENAI_API_KEY="existing-key"\n')
    workspace = tmp_path / "benchmarks"
    monkeypatch.setattr("builtins.input", lambda prompt: "openai")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "catalog", "init", str(workspace)]
    )

    cli.main()

    workspace_env = workspace / ".env.production"
    assert workspace_env.is_symlink()
    assert workspace_env.resolve() == parent_env
    assert workspace_env.read_text() == parent_env.read_text()


def test_catalog_prepare_always_selects_unapproved_models(monkeypatch, tmp_path):
    forwarded = []
    monkeypatch.setattr(
        catalog_commands, "_watch_new_main", lambda argv, **_: forwarded.append(argv)
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "catalog",
            "prepare",
            str(tmp_path / "watch.json"),
            "--against",
            str(tmp_path / "approved.json"),
            "--output",
            str(tmp_path / "candidates.json"),
        ],
    )

    cli.main()

    assert "--all-unapproved" in forwarded[0]


def test_catalog_test_writes_a_runnable_plan_for_approved_models(monkeypatch, tmp_path):
    watch = tmp_path / "watch.json"
    watch.write_text('{"prompt":"ok","discovery":[{"provider":"openai","limit":1}]}')
    approved = tmp_path / "approved.json"
    approved.write_text('{"models":[{"provider":"openai","model":"gpt-5.6-luna"}]}')
    output = tmp_path / "approved-tests.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "catalog",
            "test",
            str(watch),
            "--approved",
            str(approved),
            "--output",
            str(output),
        ],
    )

    cli.main()

    plan = json.loads(output.read_text())
    assert plan["prompt"] == "ok"
    assert plan["models"] == [{"provider": "openai", "model": "gpt-5.6-luna"}]
    assert plan["discovery"] == []


def test_catalog_test_output_reloads_with_prompt_file(monkeypatch, tmp_path, capsys):
    (tmp_path / "ask.txt").write_text("hello from file", encoding="utf-8")
    watch = tmp_path / "watch.json"
    watch.write_text(
        json.dumps(
            {
                "prompts": [{"name": "ask", "prompt_file": "ask.txt"}],
                "discovery": [{"provider": "openai", "limit": 1}],
            }
        )
    )
    approved = tmp_path / "approved.json"
    approved.write_text('{"models":[{"provider":"openai","model":"gpt-5.6-luna"}]}')
    output = tmp_path / "out" / "approved-tests.json"
    output.parent.mkdir()

    _run_cli(
        monkeypatch,
        capsys,
        "catalog",
        "test",
        str(watch),
        "--approved",
        str(approved),
        "--output",
        str(output),
    )

    reloaded = runner.load_config(output)
    assert reloaded["prompts"] == [{"name": "ask", "prompt": "hello from file"}]


def test_catalog_refresh_lists_all_missing_provider_keys_before_discovery(
    monkeypatch, tmp_path, capsys
):
    watch = tmp_path / "watch.json"
    watch.write_text(
        json.dumps(
            {
                "prompt": "ok",
                "discovery": [
                    {"provider": "openai", "limit": 1},
                    {"provider": "anthropic", "limit": 1},
                ],
            }
        )
    )
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda config, **_: (_ for _ in ()).throw(AssertionError("must not discover")),
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "catalog", "refresh", str(watch)]
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    error = capsys.readouterr().err
    assert "OPENAI_API_KEY" in error
    assert "ANTHROPIC_API_KEY" in error
    assert str(tmp_path / ".env.production") in error


def test_catalog_candidate_selection_groups_before_listing_models():
    answers = iter(["1", "1"])
    output = []

    selected = catalog_commands.interactive_catalog_candidate_selection(
        [
            {
                "provider": "openai",
                "model": "gpt-5.6-luna",
                "catalog_type": "text-ready",
            },
            {
                "provider": "openai",
                "model": "gpt-realtime-2",
                "catalog_type": "realtime",
            },
            {
                "provider": "anthropic",
                "model": "claude-sonnet-5",
                "catalog_type": "unknown",
            },
        ],
        input_fn=lambda prompt: next(answers),
        output_fn=output.append,
    )

    assert selected == [
        {"provider": "openai", "model": "gpt-5.6-luna", "catalog_type": "text-ready"}
    ]
    assert "=== Choose a provider ===" in output
    assert any("openai — 1 text-generation model" in line for line in output)
    assert "gpt-realtime-2" not in "\n".join(output)


def test_watch_new_writes_a_regular_candidate_benchmark_config(
    monkeypatch, tmp_path, august_catalog_review
):
    watch = tmp_path / "watch.json"
    watch.write_text(
        '{"prompt":"hello","max_requests":2,"max_estimated_cost_usd":0.01,'
        '"models":[{"model":"old"}]}'
    )
    approved = tmp_path / "approved.json"
    approved.write_text('{"models":[{"provider":"openai","model":"old"}]}')
    snapshot = tmp_path / "snapshot.json"
    output = tmp_path / "candidates.json"
    snapshot.write_text(
        json.dumps({"models": [{"provider": "openai", "model": "old"}]})
    )
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda value, **_: [
            {"provider": "openai", "model": "old"},
            {
                "provider": "openai",
                "model": "new",
                "catalog_type": "text-ready",
                "capabilities": {"adapter": "openai_responses"},
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {"as_of": "2026-08-31"},
            },
        ],
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "watch-new",
            str(watch),
            "--snapshot",
            str(snapshot),
            "--against",
            str(approved),
            "--write-config",
            str(output),
        ],
    )

    cli.main()

    assert json.loads(output.read_text())["models"] == [
        {
            "provider": "openai",
            "model": "new",
            "catalog_type": "text-ready",
            "capabilities": {"adapter": "openai_responses"},
            "input_cost_per_million": 1,
            "output_cost_per_million": 2,
            "pricing_metadata": {"as_of": "2026-08-31"},
        },
    ]


def test_watch_new_writes_only_smoke_eligible_candidates(
    monkeypatch, tmp_path, august_catalog_review
):
    watch = tmp_path / "watch.json"
    watch.write_text(
        json.dumps(
            {
                "prompt": "hello",
                "max_requests": 2,
                "max_estimated_cost_usd": 0.01,
                "models": [{"provider": "mock", "model": "base"}],
            }
        )
    )
    approved = tmp_path / "approved.json"
    approved.write_text('{"models":[]}')
    output = tmp_path / "candidates.json"
    ready = {
        "provider": "openai",
        "model": "ready",
        "catalog_type": "text-ready",
        "capabilities": {"adapter": "openai_responses"},
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
        "pricing_metadata": {"as_of": "2026-08-31"},
    }
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda _value, **_: [
            ready,
            {**ready, "model": "probe", "catalog_type": "text-candidate"},
        ],
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "watch-new",
            str(watch),
            "--against",
            str(approved),
            "--all-unapproved",
            "--write-config",
            str(output),
        ],
    )

    cli.main()

    assert json.loads(output.read_text())["models"] == [ready]


def test_watch_new_candidate_config_does_not_persist_inherited_headers(
    monkeypatch, tmp_path, august_catalog_review
):
    watch = tmp_path / "watch.json"
    watch.write_text(
        '{"prompt":"hello","max_requests":2,"max_estimated_cost_usd":0.01,'
        '"models":[{"model":"old"}]}'
    )
    approved = tmp_path / "approved.json"
    approved.write_text('{"models":[]}')
    output = tmp_path / "candidates.json"
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda value, **_: [
            {
                "provider": "openai",
                "model": "new",
                "catalog_type": "text-ready",
                "capabilities": {"adapter": "openai_responses"},
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {"as_of": "2026-08-31"},
                "headers": {"Authorization": "Bearer secret"},
            }
        ],
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "watch-new",
            str(watch),
            "--against",
            str(approved),
            "--all-unapproved",
            "--write-config",
            str(output),
        ],
    )

    cli.main()

    assert "secret" not in output.read_text()
    assert "headers" not in json.loads(output.read_text())["models"][0]


def test_watch_new_failed_candidate_run_does_not_advance_snapshot(
    monkeypatch, tmp_path
):
    watch = tmp_path / "watch.json"
    watch.write_text('{"prompt":"hello","models":[]}')
    approved = tmp_path / "approved.json"
    approved.write_text('{"models":[]}')
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(
        json.dumps({"models": [{"provider": "openai", "model": "old"}]})
    )
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda value, **_: [{"provider": "openai", "model": "new"}],
    )
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("failed")),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "watch-new",
            str(watch),
            "--snapshot",
            str(snapshot),
            "--against",
            str(approved),
            "--test",
            "--no-save",
        ],
    )

    with pytest.raises(SystemExit):
        cli.main()

    assert json.loads(snapshot.read_text())["models"] == [
        {"provider": "openai", "model": "old"}
    ]


def test_watch_new_can_write_all_currently_unapproved_models(
    monkeypatch, tmp_path, august_catalog_review
):
    watch = tmp_path / "watch.json"
    watch.write_text(
        '{"prompt":"hello","max_requests":2,"max_estimated_cost_usd":0.01,'
        '"models":[{"model":"old"}]}'
    )
    approved = tmp_path / "approved.json"
    approved.write_text('{"models":[{"provider":"openai","model":"old"}]}')
    output = tmp_path / "candidates.json"
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda value, **_: [
            {"provider": "openai", "model": "old"},
            {
                "provider": "openai",
                "model": "already-discovered",
                "catalog_type": "text-ready",
                "capabilities": {"adapter": "openai_responses"},
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {"as_of": "2026-08-31"},
            },
        ],
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "watch-new",
            str(watch),
            "--against",
            str(approved),
            "--all-unapproved",
            "--write-config",
            str(output),
        ],
    )

    cli.main()

    assert json.loads(output.read_text())["models"] == [
        {
            "provider": "openai",
            "model": "already-discovered",
            "catalog_type": "text-ready",
            "capabilities": {"adapter": "openai_responses"},
            "input_cost_per_million": 1,
            "output_cost_per_million": 2,
            "pricing_metadata": {"as_of": "2026-08-31"},
        }
    ]


def test_watch_new_reports_existing_output_as_a_cli_error(
    monkeypatch, tmp_path, capsys
):
    output = tmp_path / "candidates.json"
    output.write_text("{}")
    monkeypatch.setattr(
        catalog_commands,
        "_watch_new_main",
        lambda argv, prog=None: (_ for _ in ()).throw(
            ValueError(f"{output} already exists; refusing to overwrite it")
        ),
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "watch-new", "watch.json"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert f"llm-preflight: error: {output} already exists" in capsys.readouterr().err


def test_interactive_watch_reviews_unapproved_models_on_first_snapshot(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "watch.json"
    config.write_text('{"prompt":"hello","models":[{"model":"old"}]}')
    approved = tmp_path / "approved.json"
    approved.write_text(
        json.dumps({"models": [{"provider": "openai", "model": "old"}]})
    )
    snapshot = tmp_path / "snapshot.json"
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda value, **_: [
            {"provider": "openai", "model": "old"},
            {"provider": "openai", "model": "new"},
        ],
    )
    selected = []
    monkeypatch.setattr(
        catalog_commands,
        "interactive_watch_selection",
        lambda watch, approved, candidates, **kwargs: (
            selected.append((watch, approved, candidates)) or None
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "watch-new",
            str(config),
            "--snapshot",
            str(snapshot),
            "--interactive",
            "--against",
            str(approved),
        ],
    )

    cli.main()

    assert selected == [
        (
            {"prompt": "hello", "models": [{"model": "old"}]},
            {"models": [{"provider": "openai", "model": "old"}]},
            [{"provider": "openai", "model": "new"}],
        )
    ]
    assert (
        "Catalog refreshed: 2 discovered; 1 approved; 1 available for review."
        in capsys.readouterr().out
    )


def test_watch_new_interrupt_exits_cleanly(monkeypatch, tmp_path, capsys):
    config = tmp_path / "watch.json"
    config.write_text('{"prompt":"hello","models":[{"model":"candidate"}]}')
    approved = tmp_path / "approved.json"
    approved.write_text('{"models": []}')
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda value, **_: [{"provider": "openai", "model": "candidate"}],
    )
    monkeypatch.setattr(
        catalog_commands,
        "interactive_watch_selection",
        lambda *args, **kwargs: (_ for _ in ()).throw(KeyboardInterrupt),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "watch-new",
            str(config),
            "--interactive",
            "--against",
            str(approved),
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 130
    assert "Benchmark cancelled; no artifacts saved." in capsys.readouterr().err


def test_approve_model_records_a_passing_result(monkeypatch, tmp_path):
    result = tmp_path / "candidate.json"
    result.write_text(
        json.dumps(
            {
                "run_id": "run-123",
                "models": [
                    {
                        "provider": "openai",
                        "model": "candidate",
                        "name": "Candidate",
                        "summary": {"failed": 0},
                    }
                ],
            }
        )
    )
    approved = tmp_path / "approved.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "approve-model",
            "openai:candidate",
            "--from",
            str(result),
            "--approved",
            str(approved),
        ],
    )
    cli.main()
    saved = json.loads(approved.read_text())
    assert saved["models"] == [
        {"provider": "openai", "model": "candidate", "name": "Candidate"}
    ]
    assert saved["approvals"][0]["source_result"] == str(result)


def _approve_from(monkeypatch, tmp_path, result_path, model):
    approved = tmp_path / "approved.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "models",
            "approve",
            model,
            "--from",
            str(result_path),
            "--approved",
            str(approved),
        ],
    )
    cli.main()
    return json.loads(approved.read_text())["models"]


def test_models_approve_keeps_the_settings_of_the_config_that_ran(
    monkeypatch, tmp_path, capsys
):
    settings = {
        "api_key_env": "TEAM_MOCK_KEY",  # pragma: allowlist secret
        "api_version": "2024-01-01",
        "supports_temperature": False,
        "max_tokens_parameter": "max_completion_tokens",
        "input_cost_per_million": 1.5,
        "output_cost_per_million": 6.0,
        "cached_input_cost_per_million": 0.15,
        "cache_write_input_cost_per_million": 1.875,
    }
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "Reply OK",
                "repetitions": 1,
                "warmups": 0,
                "validation": {"regex": "^ok$"},
                "models": [
                    {
                        "provider": "mock",
                        "model": "candidate",
                        "response": "ok",
                        **settings,
                    }
                ],
            }
        )
    )
    monkeypatch.chdir(tmp_path)
    _main_output(monkeypatch, capsys, config, "--json")
    (result_path,) = (tmp_path / "results").glob("*.json")
    result = json.loads(result_path.read_text())
    # A mock-only run is inconclusive, and only a passing result can be approved.
    result["decision"]["state"] = "pass"
    # Added after the run: an adapter would make the mock model send a request.
    result["source_config"]["models"][0]["adapter"] = "openai_responses"
    result_path.write_text(json.dumps(result))

    (entry,) = _approve_from(monkeypatch, tmp_path, result_path, "mock:candidate")

    expected = {**settings, "adapter": "openai_responses"}
    assert {key: entry.get(key) for key in expected} == expected


def test_models_approve_leaves_models_data_prices_to_the_next_run(
    monkeypatch, tmp_path
):
    result_path = tmp_path / "result.json"
    result_path.write_text(
        json.dumps(
            {
                "source_config": {
                    "models": [
                        {
                            "provider": "mock",
                            "model": "candidate",
                            "api_key_env": "TEAM_MOCK_KEY",  # pragma: allowlist secret
                            "input_cost_per_million": 1.5,
                            "output_cost_per_million": 6.0,
                            "pricing_metadata": {"source": "models overlay"},
                        }
                    ]
                },
                "models": [
                    {
                        "provider": "mock",
                        "model": "candidate",
                        "summary": {"failed": 0},
                    }
                ],
            }
        )
    )

    entries = _approve_from(monkeypatch, tmp_path, result_path, "mock:candidate")

    assert entries == [
        {
            "provider": "mock",
            "model": "candidate",
            "api_key_env": "TEAM_MOCK_KEY",  # pragma: allowlist secret
        }
    ]


def test_models_approve_copies_nothing_from_another_model_with_the_same_name(
    monkeypatch, tmp_path
):
    result_path = tmp_path / "result.json"
    result_path.write_text(
        json.dumps(
            {
                "source_config": {
                    "models": [
                        {
                            "provider": "openrouter",
                            "model": "google/gemini-x",
                            "name": "Gemini X",
                            "api_key_env": "TEAM_OPENROUTER_VAR",  # pragma: allowlist secret
                            "input_cost_per_million": 9,
                            "output_cost_per_million": 99,
                        }
                    ]
                },
                "models": [
                    {
                        "provider": "gemini",
                        "model": "gemini-x",
                        "name": "Gemini X",
                        "summary": {"failed": 0},
                    }
                ],
            }
        )
    )

    entries = _approve_from(monkeypatch, tmp_path, result_path, "gemini:gemini-x")

    assert entries == [{"provider": "gemini", "model": "gemini-x", "name": "Gemini X"}]


def test_models_remove_deletes_a_permanent_model_and_records_when(
    monkeypatch, tmp_path
):
    approved = tmp_path / "approved.json"
    approved.write_text(
        json.dumps(
            {
                "models": [
                    {"provider": "openai", "model": "keep"},
                    {"provider": "openai", "model": "remove"},
                ],
                "approvals": [],
            }
        )
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "models",
            "remove",
            "openai:remove",
            "--approved",
            str(approved),
        ],
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "y")

    cli.main()

    saved = json.loads(approved.read_text())
    assert saved["models"] == [{"provider": "openai", "model": "keep"}]
    assert saved["removals"][0]["model"] == "remove"


def test_interactive_watch_selection_keeps_explicit_candidate_and_incumbent_choices():
    answers = iter(["2", "1", "2", "y"])
    output = []
    selected = catalog_commands.interactive_watch_selection(
        {"prompt": "hello"},
        {
            "models": [
                {"provider": "openai", "model": "incumbent-a"},
                {"provider": "openai", "model": "incumbent-b"},
            ]
        },
        [
            {"provider": "openai", "model": "candidate-a"},
            {"provider": "openai", "model": "candidate-b"},
        ],
        input_fn=lambda prompt: next(answers),
        output_fn=output.append,
    )

    assert selected is not None
    config, tests, smoke = selected
    assert config["models"] == [
        {"provider": "openai", "model": "incumbent-a"},
        {"provider": "openai", "model": "candidate-b"},
    ]
    assert tests == "exact-routing-check"
    assert smoke is True
    assert "=== Models to try ===" in output
    assert "=== Your current models ===" in output
    assert "These are not changed; they are only used for comparison." in output


def test_interactive_watch_all_excludes_the_paid_concurrency_profile():
    answers = iter(["1", "", "all", "y"])
    selected = catalog_commands.interactive_watch_selection(
        {"prompt": "hello"},
        {"models": []},
        [{"provider": "openai", "model": "candidate"}],
        input_fn=lambda _prompt: next(answers),
        output_fn=lambda _text: None,
    )

    assert selected is not None
    assert selected[1] == (
        "quick-migration-check,exact-routing-check,structured-output-check,"
        "numeric-instruction-check,strict-json-extraction,support-classification,"
        "code-patch-summary,source-grounded-quiz,refusal-boundary-check"
    )


def test_interactive_final_stage_keeps_head_to_head_models_and_requires_confirmation():
    answers = iter(["", "", "n"])
    selected = common.interactive_selection(
        {"prompt": "hello", "models": [{"provider": "openai", "model": "old"}]},
        input_fn=lambda _prompt: next(answers),
        output_fn=lambda _text: None,
        selected_models=[
            {"provider": "openai", "model": "old"},
            {"provider": "openai", "model": "candidate"},
        ],
        selected_profile_selector="",
    )

    assert selected is None


def test_interactive_budget_requires_explicit_retry_risk_confirmation():
    output = []
    config = {
        "prompt": "hello",
        "models": [{"provider": "mock", "model": "candidate"}],
        "repetitions": 1,
        "warmups": 0,
        "max_requests": 1,
    }
    accepted = common.confirm_interactive_budget(
        config,
        None,
        input_fn=lambda prompt: "ACCEPT 2",
        output_fn=output.append,
        color=True,
    )

    assert accepted is True
    assert "max_requests" not in config
    assert "This plan has 1 normal request and may make up to 2 with retries." in output
    assert "Your max_requests limit is 1." in "\n".join(output)
    assert output[0] == "\x1b[1;33m=== RETRY RISK ===\x1b[0m"


def test_interactive_budget_retries_after_an_invalid_acceptance_value():
    answers = iter(["ACCEPT 20", "ACCEPT 2"])
    output = []
    accepted = common.confirm_interactive_budget(
        {
            "prompt": "hello",
            "models": [{"provider": "mock", "model": "candidate"}],
            "repetitions": 1,
            "warmups": 0,
            "max_requests": 1,
        },
        None,
        input_fn=lambda prompt: next(answers),
        output_fn=output.append,
    )

    assert accepted is True
    assert "That does not match ACCEPT 2. Try again or press Enter to cancel." in output


def test_main_runs_benchmark_saves_and_prints_console_report(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    config.write_text('{"prompt":"hello","models":[{"model":"fake"}]}')
    result = {"models": [{"summary": {"failed": 0}}]}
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
    config.write_text('{"prompt":"hello","models":[{"model":"fake"}]}')
    result = {
        "models": [{"summary": {"failed": 0}}],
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
    config.write_text('{"prompt":"hello","models":[{"model":"fake"}]}')
    captured = {}
    result = {"models": [{"summary": {"failed": 0}}]}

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
    assert "Smoke eligibility: 0 eligible; 1 needs review." in output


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


def test_dry_run_summarizes_smoke_eligibility():
    plan = {
        "benchmark": "catalog",
        "models": [{"provider": "openai", "model": "ready"}],
        "tests": ["config prompt"],
        "requests": 1,
        "possible_requests": 1,
        "retry_max_attempts": 1,
        "estimated_cost_usd": 0.001,
        "maximum_estimated_cost_usd": 0.001,
        "pricing_warnings": [],
        "pricing_coverage": {"summary": {}},
        "smoke_eligibility": {
            "summary": {"discovered": 3, "eligible": 1, "needs_review": 2}
        },
        "configuration_warnings": [],
        "save_responses": False,
        "stop_on": "none",
    }

    output = reporting.format_dry_run_plan(plan)

    assert "Smoke eligibility: 1 eligible; 2 need review." in output


def test_dry_run_explains_each_non_eligible_model_and_that_it_does_not_block():
    plan = {
        "benchmark": "triage",
        "models": [
            {"provider": "openai", "model": "gpt-5.4-mini"},
            {"provider": "anthropic", "model": "claude-haiku-5-5"},
        ],
        "tests": ["config prompt"],
        "requests": 2,
        "possible_requests": 4,
        "retry_max_attempts": 2,
        "estimated_cost_usd": 0.0006,
        "maximum_estimated_cost_usd": 0.0012,
        "pricing_warnings": [],
        "pricing_coverage": {"summary": {}},
        "smoke_eligibility": {
            "summary": {"discovered": 2, "eligible": 0, "needs_review": 2},
            "models": [
                {
                    "provider": "openai",
                    "model": "gpt-5.4-mini",
                    "eligible": False,
                    "reason": "catalog_evidence_required",
                    "catalog_type": "unknown",
                },
                {
                    "provider": "anthropic",
                    "model": "claude-haiku-5-5",
                    "eligible": False,
                    "reason": "catalog_evidence_required",
                    "catalog_type": "unknown",
                },
            ],
        },
        "configuration_warnings": [],
        "save_responses": "failures",
        "stop_on": "none",
    }

    output = reporting.format_dry_run_plan(plan)

    assert "Smoke eligibility: 0 eligible; 2 need review." in output
    assert (
        "- openai/gpt-5.4-mini: catalog_evidence_required — declared by hand; "
        in output
    )
    assert (
        "Eligibility gates `catalog prepare`. It does not block a reviewed "
        "bounded run of text models; a live run refuses models it lists as refused."
    ) in output


def test_dry_run_distinguishes_text_and_refused_incompatible_entries():
    def entry(provider, model, reason, catalog_type):
        return {
            "provider": provider,
            "model": model,
            "eligible": False,
            "reason": reason,
            "catalog_type": catalog_type,
        }

    plan = {
        "benchmark": "triage",
        "models": [{"provider": "openai", "model": "chat"}],
        "tests": ["config prompt"],
        "requests": 1,
        "possible_requests": 1,
        "retry_max_attempts": 1,
        "estimated_cost_usd": None,
        "maximum_estimated_cost_usd": None,
        "pricing_warnings": [],
        "pricing_coverage": {},
        "smoke_eligibility": {
            "summary": {"discovered": 4, "eligible": 0, "needs_review": 4},
            "models": [
                entry("openai", "chat", "incompatible_catalog_type", "text-chat"),
                entry("openai", "img", "incompatible_catalog_type", "image"),
                entry("typesafe", "router", "catalog_evidence_required", "unknown"),
                entry("mock", "jev-2", "incompatible_catalog_type", "text-chat"),
            ],
        },
        "configuration_warnings": [],
        "save_responses": False,
        "stop_on": "none",
    }

    lines = reporting.format_dry_run_plan(plan).splitlines()

    def line_for(model):
        return next(line for line in lines if f"/{model}:" in line)

    assert "`catalog prepare` will not write it" in line_for("chat")
    assert "refuses this model" not in line_for("chat")
    assert "a live run refuses this catalogue type" in line_for("img")
    assert "a live run refuses this model" in line_for("router")
    assert "a live run refuses this model" in line_for("jev-2")
    assert not any("catalog probe" in line for line in lines)


def test_dry_run_without_an_eligibility_block_prints_no_eligibility_lines():
    plan = {
        "benchmark": "quick",
        "models": [{"provider": "mock", "model": "local"}],
        "tests": ["config prompt"],
        "requests": 1,
        "possible_requests": 1,
        "retry_max_attempts": 1,
        "estimated_cost_usd": None,
        "maximum_estimated_cost_usd": None,
        "pricing_warnings": [],
        "pricing_coverage": {},
        "configuration_warnings": [],
        "save_responses": False,
        "stop_on": "none",
    }

    output = reporting.format_dry_run_plan(plan)

    assert "Smoke eligibility" not in output
    assert "Eligibility gates" not in output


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
        '"model":"local"}],"warmups":0}'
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
        '"api_token":"dry-run-redaction-secret"}],'
        '"request":{"temperature":0,"metadata_token":"dry-run-redaction-secret",'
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
    assert parsed["models"][0]["api_token"] == "[REDACTED]"
    assert parsed["request"]["metadata_token"] == "[REDACTED]"


def test_main_can_skip_default_env_file(monkeypatch, tmp_path):
    config = tmp_path / "benchmark.json"
    config.write_text('{"prompt":"hello","models":[{"model":"fake"}]}')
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
    config.write_text('{"prompt":"hello","models":[{"model":"fake"}]}')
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
    config.write_text('{"prompt":"hello","models":[{"model":"fake"}]}')
    captured = {}
    result = {"models": [{"summary": {"failed": 0}}]}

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


def test_main_fail_fast_alias_sets_any_fail(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    config.write_text('{"prompt":"hello","models":[{"model":"fake"}]}')
    captured = {}
    result = {"models": [{"summary": {"failed": 0}}]}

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
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--fail-fast"])

    cli.main()

    assert captured["stop_on"] == "any-fail"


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
    assert output["baseline_diff"]["ok"] is True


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
        "llm_preflight.compare.compare_results", lambda *_: {"ok": False, "models": []}
    )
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
    config.write_text('{"prompt":"hello","models":[{"model":"fake"}]}')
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


def test_main_no_save_skips_artifact_writes(monkeypatch, tmp_path, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text('{"prompt":"hello","models":[{"model":"fake"}]}')
    result = {"models": [{"summary": {"failed": 0}}]}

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
    config.write_text('{"prompt":"hello","models":[{"model":"fake"}]}')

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
from llm_preflight.commands import catalog as catalog_commands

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

    monkeypatch.setattr(
        "llm_preflight.retirements.today_utc", lambda: _date(2026, 10, 9)
    )


def _audit_text(monkeypatch, capsys, tmp_path, *flags):
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), *flags]
    )
    cli.main()
    return capsys.readouterr().out.splitlines()


def test_scan_text_shows_the_expiry_notice_without_changing_the_exit(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(
        "llm_preflight.retirements.today_utc", lambda: _date(2026, 10, 25)
    )
    (tmp_path / "app.py").write_text('a = "gpt-new"\n')
    lines = _audit_text(monkeypatch, capsys, tmp_path)
    assert any("valid until 2026-10-31" in line for line in lines)
    monkeypatch.setattr(
        "llm_preflight.retirements.today_utc", lambda: _date(2026, 10, 20)
    )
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
    monkeypatch.setattr(
        "llm_preflight.retirements.today_utc", lambda: _date(2026, 10, 9)
    )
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
    assert "3 more models (2 retired, 1 retiring or stale) — use --all" == lines[-1]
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


def test_init_rejects_all_without_audit_source(monkeypatch, tmp_path, capsys):
    config_path = tmp_path / "benchmark.json"
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--init", str(config_path), "--all"]
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 2
    assert "--all requires --audit-source" in capsys.readouterr().err
    assert not config_path.exists()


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
        "Decision: none (no reference is in the retirement snapshot) — "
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
        "Decision: inconclusive — nothing was audited: no selected source file "
        "could be read as UTF-8 text."
    )
    assert (
        lines[-1]
        == "Not audited: 1 file or folder that could not be opened or read as UTF-8 text."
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
        == "Not audited: 2 files or folders that could not be opened or read as UTF-8 text."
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
    monkeypatch.setattr(
        "llm_preflight.retirements.today_utc", lambda: _date(2026, 10, 9)
    )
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
    monkeypatch.setattr(
        "llm_preflight.retirements.today_utc", lambda: _date(2026, 10, 9)
    )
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


def test_dry_run_lists_retirements_after_eligibility(
    monkeypatch, tmp_path, capsys, retirement_table
):
    config = _dry_run_config(tmp_path, "gpt-gone", "gpt-going", "gpt-5.4-mini")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--no-env-file"]
    )
    cli.main()
    out = capsys.readouterr().out
    assert "Retirements: 1 retired; 1 retiring or stale; 1 unknown." in out
    assert (
        "- openai/gpt-gone: retired 2026-10-01 — provider names gpt-new as the replacement"
        in out
    )
    assert (
        "- openai/gpt-going: retiring 2027-04-01 — no single replacement recorded"
        in out
    )
    assert "openai/gpt-5.4-mini" not in out.split("Retirements:")[1]
    assert (
        '  llm-preflight --quick "<your prompt>" --models openai:gpt-gone,openai:gpt-new --dry-run'
        in out
    )
    assert out.index("Smoke eligibility:") < out.index("Retirements:")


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
    monkeypatch.setattr(
        "llm_preflight.retirements.today_utc", lambda: _date(2026, 10, 25)
    )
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
    monkeypatch.setattr(
        "llm_preflight.retirements.today_utc", lambda: _date(2026, 10, 20)
    )
    monkeypatch.setattr(sys, "argv", argv)
    cli.main()
    assert "valid until" not in capsys.readouterr().out


def test_expiry_notice_is_skipped_when_no_selected_model_has_a_row(
    monkeypatch, tmp_path, capsys, retirement_table
):
    # The table's oldest row ends 2026-01-31; that bundled-wide date must not show.
    monkeypatch.setattr(
        "llm_preflight.retirements.today_utc", lambda: _date(2026, 1, 25)
    )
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
    monkeypatch.setattr(
        "llm_preflight.retirements.today_utc", lambda: _date(2026, 10, 25)
    )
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
        "pricing_coverage", "smoke_eligibility", "retirements", "configuration_warnings", "presets",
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
    "https://user:SENTINELUSER@proxy.example:8443/SENTINELPATH/v1;SENTINELPARAM=1"
    "?key=SENTINELQUERY#SENTINELFRAG"
)
_SENTINELS = ("SENTINELUSER", "SENTINELPATH", "SENTINELPARAM", "SENTINELQUERY")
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


def test_catalog_dry_run_json_masks_candidate_base_url(monkeypatch, tmp_path, capsys):
    watch = tmp_path / "watch.json"
    watch.write_text('{"prompt":"hello","models":[{"model":"old"}]}')
    approved = tmp_path / "approved.json"
    approved.write_text('{"models": []}')
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda _value, **_: [
            {"provider": "openai_compatible", "model": "new", "base_url": _URL_PARTS}
        ],
    )

    out = _run_cli(
        monkeypatch,
        capsys,
        "watch-new",
        str(watch),
        "--against",
        str(approved),
        "--snapshot",
        str(tmp_path / "snapshot.json"),
        "--test",
        "--dry-run",
        "--json",
    )

    assert not [word for word in _SENTINELS if word in out]
    payload = json.loads(out)
    assert payload["models"][0]["base_url"] == _MASKED_URL
    assert payload["catalog_candidates"][0]["base_url"] == _MASKED_URL


def test_catalog_write_config_keeps_its_base_url(
    monkeypatch, tmp_path, capsys, august_catalog_review
):
    watch = tmp_path / "watch.json"
    watch.write_text(
        '{"prompt":"hello","max_requests":2,"max_estimated_cost_usd":0.01,'
        '"models":[{"model":"old"}]}'
    )
    approved = tmp_path / "approved.json"
    approved.write_text('{"models":[{"provider":"openai","model":"old"}]}')
    output = tmp_path / "candidates.json"
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(
        json.dumps({"models": [{"provider": "openai", "model": "old"}]})
    )
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda _value, **_: [
            {
                "provider": "openai",
                "model": "new",
                "base_url": _URL_PARTS,
                "catalog_type": "text-ready",
                "capabilities": {"adapter": "openai_responses"},
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {"as_of": "2026-08-31"},
            }
        ],
    )

    _run_cli(
        monkeypatch,
        capsys,
        "watch-new",
        str(watch),
        "--against",
        str(approved),
        "--snapshot",
        str(snapshot),
        "--write-config",
        str(output),
    )

    assert json.loads(output.read_text())["models"][0]["base_url"] == _URL_PARTS


def test_catalog_write_config_reloads_with_prompt_file(
    monkeypatch, tmp_path, capsys, august_catalog_review
):
    (tmp_path / "ask.txt").write_text("hello from file", encoding="utf-8")
    watch = tmp_path / "watch.json"
    watch.write_text(
        json.dumps(
            {
                "prompts": [{"name": "ask", "prompt_file": "ask.txt"}],
                "max_requests": 2,
                "max_estimated_cost_usd": 0.01,
                "models": [{"model": "old"}],
            }
        )
    )
    approved = tmp_path / "approved.json"
    approved.write_text('{"models":[{"provider":"openai","model":"old"}]}')
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(
        json.dumps({"models": [{"provider": "openai", "model": "old"}]})
    )
    output = tmp_path / "out" / "candidates.json"
    output.parent.mkdir()
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda _value, **_: [
            {
                "provider": "openai",
                "model": "new",
                "catalog_type": "text-ready",
                "capabilities": {"adapter": "openai_responses"},
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {"as_of": "2026-08-31"},
            }
        ],
    )

    _run_cli(
        monkeypatch,
        capsys,
        "watch-new",
        str(watch),
        "--against",
        str(approved),
        "--snapshot",
        str(snapshot),
        "--write-config",
        str(output),
    )

    reloaded = runner.load_config(output)
    assert reloaded["prompts"] == [{"name": "ask", "prompt": "hello from file"}]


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
    assert "'presets' must be a list of strings" in err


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
    assert f"'{next(iter(overlay))}' must be" in err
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


_REPLACEMENT_CONFIGS = {
    "prompt-flag": (
        {"prompts": [{"name": "a", "prompt": "hi"}]},
        ["--prompt", "a"],
    ),
    "env": ({"environments": {"ci": {"prompt": "hi"}}}, ["--env", "ci"]),
}


@pytest.mark.parametrize("mode", [["--dry-run"], ["--doctor"], ["--no-save"]])
@pytest.mark.parametrize("replacement", sorted(_REPLACEMENT_CONFIGS))
@pytest.mark.parametrize("prompt", [5, False, 0])
def test_replaced_numeric_prompt_keeps_its_exit_codes(
    monkeypatch, tmp_path, capsys, prompt, replacement, mode
):
    extra, flags = _REPLACEMENT_CONFIGS[replacement]
    codes = []
    for base in ("hi", prompt):
        config = tmp_path / f"{len(codes)}.json"
        config.write_text(json.dumps({"prompt": base, "models": _MOCK_MODELS, **extra}))
        codes.append(_exit_code(monkeypatch, capsys, [str(config), *flags, *mode]))

    assert codes[1] == codes[0]


@pytest.mark.parametrize(
    "extra", [{"prompt": "hi"}, {"prompt": None}, {"prompt": ""}], ids=str
)
def test_string_null_and_empty_prompt_still_dry_run(
    monkeypatch, tmp_path, capsys, extra
):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps({"models": _MOCK_MODELS, **extra}))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--dry-run"])

    cli.main()

    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--dry-run", "--doctor"])
@pytest.mark.parametrize("presets", [None, False, 0, "", {}])
def test_selected_prompt_with_unset_presets_is_not_a_traceback(
    monkeypatch, tmp_path, capsys, presets, flag
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "models": _MOCK_MODELS,
                "profiles": "a",
                "prompts": [{"name": "a", "prompt": "x", "presets": presets}],
            }
        )
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), flag])

    try:
        cli.main()
    except SystemExit as exc:
        assert not exc.code

    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--dry-run", "--doctor"])
@pytest.mark.parametrize(
    "extra", [{"presets": ""}, {"presets": {}}, {"presets": {"structured": True}}]
)
def test_top_level_empty_presets_still_load(monkeypatch, tmp_path, capsys, extra, flag):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps({"prompt": "hi", "models": _MOCK_MODELS, **extra}))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), flag])

    try:
        cli.main()
    except SystemExit as exc:
        assert not exc.code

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
    assert "prompt 'a'" in err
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
        models=[{"provider": "openai_compatible", "model": "unpriced"}],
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
@pytest.mark.parametrize("value", ["nan", "inf", pytest.param(10**400, id="huge-int")])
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
    assert f"{key} must be a number" in dry[2]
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


def test_catalog_watch_dry_run_breach_exits_nonzero(monkeypatch, tmp_path, capsys):
    watch = tmp_path / "watch.json"
    watch.write_text(
        '{"prompt":"hello","repetitions":3,"max_requests":1,"models":[{"model":"old"}]}'
    )
    approved = tmp_path / "approved.json"
    approved.write_text('{"models": []}')
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda _value, **_: [{"provider": "mock", "model": "new", "response": "ok"}],
    )
    code, out, err = _cap_cli(
        monkeypatch,
        capsys,
        "watch-new",
        str(watch),
        "--against",
        str(approved),
        "--snapshot",
        str(tmp_path / "snapshot.json"),
        "--test",
        "--dry-run",
    )
    assert code == 2
    assert "RUN PLAN" in out, (out, err)
    assert "possible requests" in err
    assert "exceed max_requests 1" in err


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
    monkeypatch.setattr(
        "llm_preflight.retirements.today_utc", lambda: _date(2026, 10, 9)
    )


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
    return code, capsys.readouterr().out.splitlines()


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


def test_changed_since_dry_run_json_keeps_the_ignored_owner_price_warning(
    monkeypatch, tmp_path, capsys
):
    previous = tmp_path / "previous.json"
    previous.write_text('{"models": []}')
    codes = _owner_dry_run_codes(
        monkeypatch, tmp_path, capsys, "--changed-since", str(previous)
    )
    assert codes == ["owner_price_ignored"]


def test_interactive_dry_run_json_keeps_the_ignored_owner_price_warning(
    monkeypatch, tmp_path, capsys
):
    answers = iter(["all", "", "1", "1", "y"])
    monkeypatch.setattr(
        common, "interactive_input", lambda prompt, json_output: next(answers)
    )
    codes = _owner_dry_run_codes(monkeypatch, tmp_path, capsys, "--interactive")
    assert codes == ["owner_price_ignored"]


def test_doctor_does_not_echo_a_non_numeric_owner_price(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(
        "llm_preflight.retirements.today_utc", lambda: _date(2026, 11, 12)
    )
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


def test_interactive_changed_since_preview_shows_the_ignored_owner_price(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(_OWNER_CACHED_ONLY_JSON)
    previous = tmp_path / "previous.json"
    previous.write_text('{"models": []}')
    answers = iter(["all", "", "1", "1", "y"])
    monkeypatch.setattr(
        common, "interactive_input", lambda prompt, json_output: next(answers)
    )
    argv = ["llm-preflight", str(config), "--dry-run", "--json", "--interactive"]
    monkeypatch.setattr(sys, "argv", [*argv, "--changed-since", str(previous)])
    cli.main()
    assert "owner cached_input_cost_per_million 0.9 ignored" in capsys.readouterr().err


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


def _canary_config(tmp_path):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"Reply with ok","validation":{"exact":"ok"},'
        '"models":[{"provider":"mock","model":"local","response":"ok",'
        '"input_cost_per_million":1,"output_cost_per_million":1}],'
        '"max_requests":12,"max_estimated_cost_usd":0.01}'
    )
    return config


def _canary_approve(monkeypatch, config, approval, *extra, ceiling="0.05", now=None):
    expiry = (now or datetime.now(timezone.utc)) + timedelta(days=30)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "canary",
            "approve",
            str(config),
            "--approval",
            str(approval),
            "--period-ceiling-usd",
            ceiling,
            "--period-max-requests",
            "100",
            "--note",
            "Reviewed.",
            "--expires-at",
            expiry.isoformat(),
            *extra,
        ],
    )
    cli.main()


def test_canary_approve_prints_the_plan_and_writes_a_standing_approval(
    monkeypatch, tmp_path, capsys
):
    config = _canary_config(tmp_path)
    approval = tmp_path / "canary.approval.json"

    _canary_approve(monkeypatch, config, approval)

    assert "No request was sent." in capsys.readouterr().out
    written = json.loads(approval.read_text())
    assert written["kind"] == "llm-preflight-standing-approval"
    assert written["authorizes_paid_run"] is False
    assert written["bounds"]["period_ceiling_usd"] == 0.05
    assert written["bounds"]["period_max_runs"] >= 1
    for key in ("plan_sha256", "contract_sha256", "routes_sha256", "selection_sha256"):
        assert len(written[key]) == 64
    with pytest.raises(SystemExit) as exc:
        _canary_approve(monkeypatch, config, approval)
    assert exc.value.code == 2
    assert "already exists" in capsys.readouterr().err
    _canary_approve(monkeypatch, config, approval, "--replace")


def test_canary_approve_refuses_a_ceiling_below_one_run_and_writes_nothing(
    monkeypatch, tmp_path, capsys
):
    approval = tmp_path / "canary.approval.json"
    plan = planning.dry_run_plan(
        planning.load_candidate_config(_canary_config(tmp_path)), None
    )
    too_small = str(plan["maximum_estimated_cost_usd"] / 2)

    with pytest.raises(SystemExit) as exc:
        _canary_approve(
            monkeypatch, tmp_path / "benchmark.json", approval, ceiling=too_small
        )

    assert exc.value.code == 2
    assert not approval.exists()
    assert "do not fit one run" in capsys.readouterr().err


def test_canary_approve_refuses_concurrency_zero_and_writes_nothing(
    monkeypatch, tmp_path, capsys
):
    config = _canary_config(tmp_path)
    data = json.loads(config.read_text())
    config.write_text(json.dumps({**data, "concurrency": 0}))
    approval = tmp_path / "canary.approval.json"

    with pytest.raises(SystemExit) as exc:
        _canary_approve(monkeypatch, config, approval)

    assert exc.value.code == 2
    assert not approval.exists()
    assert "'concurrency' must be an integer of at least 1" in capsys.readouterr().err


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


def _standing_for(config, created=_CREATED):
    from llm_preflight.approval import create_standing_approval

    fingerprints = {
        "contract_sha256": "c" * 64,
        "routes_sha256": "r" * 64,
        "selection_sha256": "s" * 64,
    }
    receipt = create_standing_approval(
        _plan_on(config, created.date()),
        fingerprints,
        period_ceiling_usd=1.0,
        period_max_requests=100,
        note="Reviewed.",
        expires_at="2027-06-01T00:00:00+00:00",
        now=created,
    )
    return receipt, fingerprints


def _verify_on(receipt, fingerprints, config, plan_day, now):
    from llm_preflight.approval import verify_standing_approval

    plan = _plan_on(config, plan_day)
    return verify_standing_approval(receipt, plan, fingerprints, now=now)


def test_dry_run_plan_today_drives_pricing_status():
    from datetime import date

    before = _plan_on(_STALE_CONFIG, date(2026, 11, 30))
    after = _plan_on(_STALE_CONFIG, date(2027, 3, 1))

    assert before["pricing_coverage"]["models"][0]["status"] == "priced"
    assert after["pricing_coverage"]["models"][0]["status"] == "stale"
    assert before["pricing_warnings"] != after["pricing_warnings"]


def test_standing_approval_survives_stale_snapshot_and_retirement_date():
    """Staleness never changes the plan hash; a passed retirement date does."""
    from llm_preflight.approval import standing_approval_plan_date

    for config, on_a_later_plan_day in (
        (_STALE_CONFIG, "recorded"),
        (_RETIRING_CONFIG, "mismatch"),
    ):
        receipt, fingerprints = _standing_for(config)
        plan_date = standing_approval_plan_date(receipt)
        for later in (
            datetime(2027, 1, 22, tzinfo=timezone.utc),
            datetime(2027, 3, 1, tzinfo=timezone.utc),
        ):
            kept = _verify_on(receipt, fingerprints, config, plan_date, later)
            assert kept["state"] == "recorded"
            drifted = _verify_on(receipt, fingerprints, config, later.date(), later)
            assert drifted["state"] == on_a_later_plan_day


def test_standing_approval_void_on_scheduled_price_change(monkeypatch):
    from datetime import date

    from llm_preflight import pricing

    key = ("gemini", "gemini-4-argon")
    price = {
        "input_cost_per_million": 99.0,
        "output_cost_per_million": 99.0,
        "cached_input_cost_per_million": 9.0,
    }
    pending = {key: (date(2099, 1, 1), price)}
    in_force = {key: (date(2000, 1, 1), price)}
    monkeypatch.setattr(pricing, "PUBLIC_PRICING_CHANGES", pending)
    receipt, fingerprints = _standing_for(_PRICE_CHANGE_CONFIG)
    monkeypatch.setattr(pricing, "PUBLIC_PRICING_CHANGES", in_force)

    result = _verify_on(
        receipt, fingerprints, _PRICE_CHANGE_CONFIG, _CREATED.date(), _CREATED
    )

    assert result["state"] == "mismatch"
    assert "plan_sha256" in result["reason"]
    assert "maximum_estimated_cost_usd_per_run" in result["reason"]


def test_canary_approve_plan_and_receipt_share_one_clock(monkeypatch, tmp_path):
    from datetime import date

    class Late(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 30, 23, 59, 59, tzinfo=tz)

    seen = []
    real = planning.dry_run_plan

    def spy(config, selector, today=None, **kwargs):
        seen.append(today)
        return real(config, selector, today=today, **kwargs)

    monkeypatch.setattr(canary_commands, "datetime", Late)
    monkeypatch.setattr(planning, "dry_run_plan", spy)
    approval = tmp_path / "a.json"

    _canary_approve(
        monkeypatch,
        _canary_config(tmp_path),
        approval,
        now=datetime(2026, 11, 30, 23, 59, 59, tzinfo=timezone.utc),
    )

    created = json.loads(approval.read_text())["created_at"]
    assert seen == [date(2026, 11, 30)]
    assert created.startswith("2026-11-30T23:59:59")


def test_canary_approve_tests_spellings_give_the_runs_selection_digest(
    monkeypatch, tmp_path, capsys
):
    config = _canary_config(tmp_path)
    config.write_text(
        config.read_text().replace('"max_requests":12', '"max_requests":100')
    )
    digests = set()
    for index, spelling in enumerate(
        (
            "quick-migration-check,exact-routing-check",
            "exact-routing-check,quick-migration-check",
        )
    ):
        approval = tmp_path / f"a{index}.json"
        _canary_approve(monkeypatch, config, approval, "--tests", spelling)
        digests.add(json.loads(approval.read_text())["selection_sha256"])
    assert len(digests) == 1

    out = tmp_path / "results"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(config),
            "--tests",
            "quick-migration-check,exact-routing-check",
            "--no-env-file",
            "--output-dir",
            str(out),
        ],
    )
    with pytest.raises(SystemExit):
        cli.main()
    recorded = {
        json.loads(f.read_text())["selection_sha256"] for f in out.glob("*.json")
    }
    assert recorded == digests


def test_canary_approve_names_its_replace_flag(monkeypatch, tmp_path, capsys):
    config = _canary_config(tmp_path)
    approval = tmp_path / "a.json"
    _canary_approve(monkeypatch, config, approval)
    with pytest.raises(SystemExit):
        _canary_approve(monkeypatch, config, approval)
    err = capsys.readouterr().err
    assert "use --replace" in err
    assert "--replace-approval-receipt" not in err


def test_canary_approve_oversized_ceiling_exits_2(monkeypatch, tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        _canary_approve(
            monkeypatch,
            _canary_config(tmp_path),
            tmp_path / "a.json",
            ceiling="1e30",
        )
    assert exc.value.code == 2
    assert "Traceback" not in capsys.readouterr().err
    assert not (tmp_path / "a.json").exists()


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


def test_init_flag_refuses_audit_source(monkeypatch, tmp_path, capsys):
    config_path = tmp_path / "benchmark.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "--init", str(config_path), "--audit-source", str(tmp_path)],
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 2
    assert "--init cannot be combined with --audit-source" in capsys.readouterr().err
    assert not config_path.exists()


def test_matrix_on_a_config_without_profiles_prints_a_filled_table(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps(init_command.starter_config()))
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--matrix", "--no-save"]
    )

    monkeypatch.chdir(tmp_path)  # reads no .env or models data file of the run

    with pytest.raises(SystemExit) as stopped:
        cli.main()

    out, err = capsys.readouterr()
    # A mock-only run exits 3 (inconclusive); any other code explains itself.
    assert stopped.value.code == 3, err
    assert "| Model | prompt |" in out
    assert "| Model | |" not in out


def _watch_refresh_setup(monkeypatch, tmp_path):
    watch = tmp_path / "watch.json"
    watch.write_text('{"prompt":"hello","models":[{"model":"old"}]}')
    approved = tmp_path / "approved.json"
    approved.write_text('{"models": []}')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda _value, **_: [{"provider": "openai", "model": "new"}],
    )
    return watch, approved


def test_catalog_refresh_no_save_leaves_no_run_lock(monkeypatch, tmp_path):
    watch, approved = _watch_refresh_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark",
        lambda *args, **kwargs: {"models": [{"summary": {}}]},
    )
    monkeypatch.setattr(
        "llm_preflight.reporting.console_report", lambda *args, **kwargs: "rendered"
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "catalog",
            "refresh",
            str(watch),
            "--snapshot",
            str(tmp_path / "snapshot.json"),
            "--against",
            str(approved),
            "--test",
            "--no-save",
        ],
    )

    try:
        cli.main()
    except SystemExit:
        pass

    assert not (tmp_path / "results").exists() or not list(
        (tmp_path / "results").iterdir()
    )


def test_catalog_refresh_interactive_dry_run_prints_the_plan_once(
    monkeypatch, tmp_path, capsys
):
    watch, approved = _watch_refresh_setup(monkeypatch, tmp_path)
    config = {
        "prompt": "hi",
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
    }
    monkeypatch.setattr(
        catalog_commands,
        "interactive_watch_selection",
        lambda *args, **kwargs: (config, None, False),
    )
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark",
        lambda *a, **kw: pytest.fail("unexpected benchmark"),
    )
    monkeypatch.setattr("builtins.input", lambda _prompt: "")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "catalog",
            "refresh",
            str(watch),
            "--snapshot",
            str(tmp_path / "snapshot.json"),
            "--against",
            str(approved),
            "--interactive",
            "--dry-run",
        ],
    )

    cli.main()

    assert capsys.readouterr().out.count("Requests:") == 1


def test_quick_run_with_an_unknown_provider_keeps_its_run_exit_code(
    monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark",
        lambda *a, **kw: {"models": [{"summary": {}}]},
    )
    monkeypatch.setattr(
        "llm_preflight.reporting.console_report", lambda *a, **kw: "rendered"
    )
    monkeypatch.setattr(common, "result_exit_code", lambda result: 1)
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "--quick", "x", "--models", "foo:bar", "--no-save"],
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 1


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


def test_catalog_refresh_no_save_still_refuses_a_held_result_directory_lock(
    monkeypatch, tmp_path, capsys
):
    watch, approved = _watch_refresh_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark",
        lambda *a, **kw: pytest.fail("unexpected benchmark"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "catalog",
            "refresh",
            str(watch),
            "--snapshot",
            str(tmp_path / "snapshot.json"),
            "--against",
            str(approved),
            "--test",
            "--no-save",
        ],
    )

    with runner.benchmark_run_lock(tmp_path / "results"):
        with pytest.raises(SystemExit) as exc_info:
            cli.main()
        assert sorted(path.name for path in (tmp_path / "results").iterdir()) == [
            ".llm-preflight.run.lock"
        ]

    assert exc_info.value.code == 2
    assert "a benchmark is already running" in capsys.readouterr().err


def test_catalog_refresh_interactive_smoke_dry_run_shows_the_smoke_plan(
    monkeypatch, tmp_path, capsys
):
    watch, approved = _watch_refresh_setup(monkeypatch, tmp_path)
    config = {
        "prompt": "hi",
        "repetitions": 3,
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
    }
    monkeypatch.setattr(
        catalog_commands,
        "interactive_watch_selection",
        lambda *args, **kwargs: (config, None, False),
    )
    monkeypatch.setattr("builtins.input", lambda _prompt: "")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "catalog",
            "refresh",
            str(watch),
            "--snapshot",
            str(tmp_path / "snapshot.json"),
            "--against",
            str(approved),
            "--interactive",
            "--smoke",
            "--dry-run",
        ],
    )

    cli.main()

    out = capsys.readouterr().out
    assert out.count("Requests:") == 1
    assert "Requests: 1 nominal" in out


def test_missing_discovery_keys_lists_a_shared_key_once(monkeypatch):
    monkeypatch.delenv("SHARED_DISCOVERY_KEY", raising=False)
    config = {
        "discovery": [
            {
                "provider": "openai",
                "api_key_env": "SHARED_DISCOVERY_KEY",  # pragma: allowlist secret
            },
            {
                "provider": "anthropic",
                "api_key_env": "SHARED_DISCOVERY_KEY",  # pragma: allowlist secret
            },
        ]
    }

    assert catalog_commands._missing_discovery_keys(config) == ["SHARED_DISCOVERY_KEY"]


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


def test_interactive_rejects_a_negative_run_count_before_the_first_prompt(
    monkeypatch, tmp_path, capsys
):
    config = _write_mock_config(tmp_path, warmups=-1)
    asked = []
    monkeypatch.setattr("builtins.input", lambda *args: asked.append(args) or "")

    _assert_rejected_before_any_request(
        monkeypatch, tmp_path, capsys, [str(config), "--interactive"], "warmups"
    )

    assert asked == []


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
    monkeypatch.setattr("llm_preflight.client.open_public_url", opener)
    monkeypatch.setattr("llm_preflight.catalog.open_public_url", opener)
    monkeypatch.setattr("llm_preflight.client.require_http_url", lambda *a, **k: None)
    return sent


@pytest.mark.parametrize("mode", [[], ["--dry-run"], ["--interactive"]])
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
    assert "base_url is masked" in captured.err
    assert sent == []


@pytest.mark.parametrize(
    "argv", [["--quick", "hi"], ["--init", "x.json"]], ids=["quick", "init"]
)
def test_trust_result_routes_requires_replay(tmp_path, monkeypatch, capsys, argv):
    monkeypatch.chdir(tmp_path)

    code, captured = _run_main(monkeypatch, capsys, *argv, "--trust-result-routes")

    assert not (tmp_path / "x.json").exists()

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
    monkeypatch.setattr("llm_preflight.client.open_public_url", opener)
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
        common._check_result_dir_lock(tmp_path),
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


def _canary_run_exit(monkeypatch, config, tmp_path, *extra):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "canary",
            "run",
            str(config),
            "--baseline",
            str(tmp_path / "baseline.json"),
            "--fingerprint-out",
            str(tmp_path / "fingerprint.json"),
            "--output-dir",
            str(tmp_path / "out"),
            "--no-env-file",
            *extra,
        ],
    )
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code
    return 0


def _canary_budget_config(tmp_path, max_requests, profiles=None):
    config = tmp_path / "budget.json"
    extra = f'"profiles":"{profiles}",' if profiles else ""
    config.write_text(
        '{"prompt":"Reply with ok","validation":{"exact":"ok"},'
        '"models":[{"provider":"mock","model":"local","response":"ok",'
        '"input_cost_per_million":1,"output_cost_per_million":1}],'
        f'{extra}"repetitions":1,"warmups":0,"max_requests":{max_requests}}}'
    )
    return config


def test_canary_run_refuses_a_tests_selection_over_the_request_cap(
    monkeypatch, tmp_path, capsys
):
    config = _canary_budget_config(tmp_path, 2)
    assert (
        planning.dry_run_plan(planning.load_candidate_config(config), None)[
            "possible_requests"
        ]
        == 2
    )

    code = _canary_run_exit(monkeypatch, config, tmp_path, "--tests", "all")

    assert code == 2
    assert "exceed max_requests 2" in capsys.readouterr().err


def test_canary_run_budgets_the_tests_selection_not_the_default(
    monkeypatch, tmp_path, capsys
):
    config = _canary_budget_config(tmp_path, 6, profiles="all")
    migrated = planning.load_candidate_config(config)
    assert planning.dry_run_plan(migrated, None)["possible_requests"] > 6
    assert (
        planning.dry_run_plan(migrated, "exact-routing-check")["possible_requests"] == 6
    )

    code = _canary_run_exit(
        monkeypatch, config, tmp_path, "--tests", "exact-routing-check"
    )

    assert code == 0
    assert "exceed max_requests" not in capsys.readouterr().err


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
    monkeypatch.setattr(
        "llm_preflight.catalog.discover_models",
        lambda source: [{"provider": "mock", "model": "same-id", "response": "ok"}],
    )
    config = _write_named_entries_config(
        tmp_path,
        SAME_MODEL_ROUTES[:1],
        discovery=[{"provider": "mock", "limit": 1}],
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


def test_models_approve_refuses_a_model_the_result_holds_twice(
    monkeypatch, tmp_path, capsys
):
    result_path = _shared_entries_result(tmp_path)
    approved = tmp_path / "approved.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "models",
            "approve",
            "mock:same-id",
            "--from",
            str(result_path),
            "--approved",
            str(approved),
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert err.count("error:") == 1
    assert "2 entries for mock:same-id (route-a, route-b)" in err
    assert not approved.exists()


def test_models_approve_accepts_a_unique_model_beside_shared_entries(
    monkeypatch, tmp_path, capsys
):
    result_path = _shared_entries_result(tmp_path)
    approved = tmp_path / "approved.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "models",
            "approve",
            "mock:solo",
            "--from",
            str(result_path),
            "--approved",
            str(approved),
        ],
    )

    cli.main()

    assert [m["model"] for m in json.loads(approved.read_text())["models"]] == ["solo"]


def _changed_since_run(monkeypatch, tmp_path, *extra):
    config = tmp_path / "benchmark.json"
    config.write_text(_OWNER_CACHED_ONLY_JSON)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--json", *extra]
    )
    cli.main()


def test_changed_since_accepts_the_list_that_catalog_prints(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(_OWNER_CACHED_ONLY_JSON)
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--catalog"])
    cli.main()
    catalog = capsys.readouterr().out
    assert isinstance(json.loads(catalog), list)
    previous = tmp_path / "catalog.json"
    previous.write_text(catalog)

    _changed_since_run(monkeypatch, tmp_path, "--changed-since", str(previous))

    assert json.loads(capsys.readouterr().out)["models"] == []


@pytest.mark.parametrize(
    "content",
    [
        '{"other": []}',
        '{"models": "gpt"}',
        '"text"',
        "5",
        "null",
        "[1, 2]",
        '[{"provider": "openai"}]',
        '[{"model": "x", "provider": ["a"]}]',
        '{"models": [{"model": "x", "provider": {"a": 1}}]}',
    ],
)
def test_changed_since_rejects_other_shapes_with_exit_2(
    monkeypatch, tmp_path, capsys, content
):
    previous = tmp_path / "previous.json"
    previous.write_text(content)

    with pytest.raises(SystemExit) as exc:
        _changed_since_run(monkeypatch, tmp_path, "--changed-since", str(previous))

    assert exc.value.code == 2
    assert "--changed-since" in capsys.readouterr().err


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
    monkeypatch.setattr(
        "llm_preflight.retirements.today_utc", lambda: date(2026, 11, 20)
    )
    config = tmp_path / "live.json"

    assert _provider_init(monkeypatch, config, "old-model") == 0

    assert capsys.readouterr().err == warning
    assert json.loads(config.read_text())["models"][0]["model"] == "old-model"


def _without_a_terminal(monkeypatch, text=""):
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))


def test_catalog_init_without_a_terminal_exits_2_and_names_providers(
    monkeypatch, tmp_path, capsys
):
    _without_a_terminal(monkeypatch)
    workspace = tmp_path / "bench"

    assert _cli(monkeypatch, "catalog", "init", str(workspace)) == 2

    err = capsys.readouterr().err
    assert "stdin is not a terminal" in err
    assert "--providers LIST (or all)" in err
    assert "Benchmark" not in err
    assert not workspace.exists()


def test_catalog_init_with_closed_stdin_exits_2(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(sys, "stdin", None)

    assert _cli(monkeypatch, "catalog", "init", str(tmp_path / "bench")) == 2
    assert "--providers" in capsys.readouterr().err


def test_catalog_init_on_an_existing_workspace_without_a_terminal_names_replace(
    monkeypatch, tmp_path, capsys
):
    workspace = tmp_path / "bench"
    args = ("catalog", "init", str(workspace))
    assert _cli(monkeypatch, *args, "--providers", "openai") == 0
    watch = (workspace / "watch.json").read_bytes()
    _without_a_terminal(monkeypatch)

    assert _cli(monkeypatch, *args) == 2

    assert "--replace" in capsys.readouterr().err
    assert (workspace / "watch.json").read_bytes() == watch


@pytest.mark.parametrize(
    ("error", "terminal"), [(KeyboardInterrupt, False), (EOFError, True)]
)
def test_catalog_init_cancelled_by_a_person_still_exits_130(
    monkeypatch, tmp_path, capsys, error, terminal
):
    def cancel(_prompt=""):
        raise error

    stdin = io.StringIO()
    stdin.isatty = lambda: terminal
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr("builtins.input", cancel)

    assert _cli(monkeypatch, "catalog", "init", str(tmp_path / "bench")) == 130
    assert capsys.readouterr().err == "Catalog setup cancelled; no files changed.\n"


def test_catalog_init_takes_a_piped_answer(monkeypatch, tmp_path):
    _without_a_terminal(monkeypatch, "openai\n")
    workspace = tmp_path / "bench"

    assert _cli(monkeypatch, "catalog", "init", str(workspace)) == 0
    assert (workspace / "watch.json").exists()


def test_init_interactive_end_of_input_names_the_options(monkeypatch, tmp_path, capsys):
    _without_a_terminal(monkeypatch)

    code = _cli(monkeypatch, "init", "--template", "provider", "--interactive")

    assert code == 2
    err = capsys.readouterr().err
    assert all(name in err for name in ("--provider", "--model", "--api-key-env"))


def test_models_remove_end_of_input_says_to_use_a_terminal(
    monkeypatch, tmp_path, capsys
):
    approved = tmp_path / "approved.json"
    approved.write_text('{"models": [{"provider": "openai", "model": "gpt-test"}]}')
    before = approved.read_bytes()
    _without_a_terminal(monkeypatch)

    code = _cli(
        monkeypatch, "models", "remove", "openai:gpt-test", "--approved", str(approved)
    )

    assert code == 2
    assert "run it in a terminal" in capsys.readouterr().err
    assert approved.read_bytes() == before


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


def test_candidate_selection_with_closed_stdin_exits_2(
    monkeypatch, tmp_path, capsys, august_catalog_review
):
    watch = tmp_path / "watch.json"
    watch.write_text(
        '{"prompt":"hello","max_requests":2,"max_estimated_cost_usd":0.01,'
        '"models":[{"model":"old"}]}'
    )
    approved = tmp_path / "approved.json"
    approved.write_text('{"models":[{"provider":"openai","model":"old"}]}')
    snapshot = tmp_path / "snapshot.json"
    output = tmp_path / "candidates.json"
    snapshot.write_text(
        json.dumps({"models": [{"provider": "openai", "model": "old"}]})
    )
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda value, **_: [
            {"provider": "openai", "model": "old"},
            {
                "provider": "openai",
                "model": "new",
                "catalog_type": "text-ready",
                "capabilities": {"adapter": "openai_responses"},
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {"as_of": "2026-08-31"},
            },
        ],
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "watch-new",
            str(watch),
            "--snapshot",
            str(snapshot),
            "--against",
            str(approved),
            "--write-config",
            str(output),
            "--select-candidates",
        ],
    )

    monkeypatch.setattr(sys, "stdin", None)

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 2
    assert "run it in a terminal" in capsys.readouterr().err
    assert not output.exists()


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


@pytest.mark.parametrize("answer", ["", "n", "no", "maybe"])
def test_catalog_probe_sends_nothing_without_a_yes(
    monkeypatch, tmp_path, capsys, answer
):
    config = tmp_path / "watch.json"
    config.write_text(
        '{"prompt":"Reply with ok",'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )
    candidate = {"provider": "mock", "model": "local", "catalog_type": "text-candidate"}
    monkeypatch.setattr(
        "llm_preflight.capability_ledger.apply_probe_evidence",
        lambda *_args: [candidate],
    )
    monkeypatch.setattr(common, "interactive_input", lambda *_args: answer)
    monkeypatch.setattr(
        "llm_preflight.catalog_probe.probe_model",
        lambda *_args: pytest.fail("no probe may be sent"),
    )
    argv = ["probe", str(config), "--no-env-file", "--models", "all"]

    catalog_commands.catalog_main([*argv, "--ledger", str(tmp_path / "ledger.json")])

    assert "Cancelled." in capsys.readouterr().out
    assert not (tmp_path / "ledger.json").exists()


def test_catalog_probe_with_nothing_selected_never_asks_to_run(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "watch.json"
    config.write_text(
        '{"prompt":"Reply with ok",'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )
    candidate = {"provider": "mock", "model": "local", "catalog_type": "text-candidate"}
    monkeypatch.setattr(
        "llm_preflight.capability_ledger.apply_probe_evidence",
        lambda *_args: [candidate],
    )
    asked = []
    monkeypatch.setattr(
        common, "interactive_input", lambda prompt: asked.append(prompt) or ""
    )
    monkeypatch.setattr(
        "llm_preflight.catalog_probe.probe_model",
        lambda *_args: pytest.fail("no probe may be sent"),
    )
    argv = ["probe", str(config), "--no-env-file"]

    catalog_commands.catalog_main([*argv, "--ledger", str(tmp_path / "ledger.json")])

    assert len(asked) == 1
    assert asked[0].startswith("Select text models to probe")
    out = capsys.readouterr().out
    assert "Cancelled." in out
    assert "paid compatibility request" not in out


_SHAPE_MODEL = {"provider": "mock", "model": "m"}
_SHAPE_CONFIG = {"prompt": "hi", "models": [_SHAPE_MODEL]}
_SHAPE_RETRY = {"retry": {"max_attempts": []}}
_WRONG_APPROVED = {
    "a list": [],
    "models: 1": {"models": 1},
    "models: [1]": {"models": [1]},
}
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
_APPROVE = ["models", "approve", "mock:m", "--from", "result.json"]
_APPROVED_COMMANDS = {
    "models approve": [*_APPROVE, "--approved", "bad.json"],
    "models remove": ["models", "remove", "mock:m", "--approved", "bad.json"],
    "catalog test": [
        *["catalog", "test", "config.json", "--approved", "bad.json"],
        *["--output", "out.json"],
    ],
    "catalog refresh --against": [
        *["catalog", "refresh", "config.json", "--against", "bad.json"],
        "--test",
    ],
}
_CONFIG_COMMANDS = {
    "run": ["config.json", "--no-save"],
    "dry run": ["config.json", "--dry-run"],
    "catalog refresh": ["catalog", "refresh", "config.json"],
    "catalog probe": ["catalog", "probe", "config.json"],
    "pricing-refresh": ["pricing-refresh", "config.json", "--offline"],
}


_FOUNDRY_NUMERIC = {"provider": "foundry", "model": 1}
_FOUNDRY_PRICE_COMMANDS = ("catalog refresh", "catalog probe", "pricing-refresh")


def _wrong_shape_cases():
    for command, argv in _APPROVED_COMMANDS.items():
        for shape, bad in _WRONG_APPROVED.items():
            files = {"config.json": _SHAPE_CONFIG, "bad.json": bad}
            files["result.json"] = {"models": [_SHAPE_MODEL]}
            yield pytest.param(argv, files, id=f"{command}-{shape}")
    for shape, bad in _WRONG_APPROVED.items():
        files = {"result.json": bad}
        yield pytest.param(_APPROVE, files, id=f"models approve --from-{shape}")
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
    for key in ("provider", "model"):
        approved = {"models": [{**_SHAPE_MODEL, key: ["x"]}]}
        files = {"config.json": _SHAPE_CONFIG, "bad.json": approved}
        for command in ("catalog test", "catalog refresh --against"):
            argv = _APPROVED_COMMANDS[command]
            yield pytest.param(argv, files, id=f"{command}-{key} list")


@pytest.mark.parametrize(("argv", "files"), _wrong_shape_cases())
def test_wrong_shape_exits_2(monkeypatch, tmp_path, capsys, argv, files):
    monkeypatch.chdir(tmp_path)
    for name, content in files.items():
        (tmp_path / name).write_text(json.dumps(content), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    monkeypatch.setattr("builtins.input", lambda *_: "n")

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 2
    assert "error:" in capsys.readouterr().err
    assert not (tmp_path / "out.json").exists()


def _run_numeric_model(monkeypatch, tmp_path, entry):
    """A live run of model ID 1, answered in process; returns exit code and bodies."""
    sent = []
    chunk = {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
    usage = {"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    reply = f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(usage)}\n\n"

    def fake_open(request, timeout):
        sent.append(json.loads(request.data))
        return io.BytesIO((reply + "data: [DONE]\n\n").encode())

    monkeypatch.setattr("llm_preflight.client.open_public_url", fake_open)
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *_a, **_k: [(2, 1, 6, "", ("93.184.216.34", 443))],
    )
    monkeypatch.chdir(tmp_path)
    config = {"prompt": "hi", "models": [{**entry, "model": 1}]}
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "config.json", "--no-save"])
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code, sent
    return 0, sent


def test_numeric_model_id_still_runs_on_a_compatible_route(monkeypatch, tmp_path):
    entry = {
        "provider": "openai_compatible",
        "base_url": "https://example.com/v1",
        "input_cost_per_million": 1,
        "output_cost_per_million": 1,
    }

    code, sent = _run_numeric_model(monkeypatch, tmp_path, entry)

    assert code == 0
    assert sent[0]["model"] == 1


def test_numeric_model_id_on_an_owner_priced_foundry_route_is_not_refused(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("FOUNDRY_API_KEY", "fake-key")
    entry = {
        "provider": "foundry",
        "base_url": "https://r.services.ai.azure.com/openai/v1",
        "deployment": "d",
        "deployment_type": "global",
        "input_cost_per_million": 1,
        "output_cost_per_million": 1,
    }

    _run_numeric_model(monkeypatch, tmp_path, entry)

    assert "must be a string" not in capsys.readouterr().err


def _run_catalog_test(monkeypatch, tmp_path, approved):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.json").write_text(json.dumps(_SHAPE_CONFIG), encoding="utf-8")
    (tmp_path / "ok.json").write_text(json.dumps(approved), encoding="utf-8")
    argv = ["llm-preflight", "catalog", "test", "config.json"]
    argv += ["--approved", "ok.json", "--output", "out.json"]
    monkeypatch.setattr(sys, "argv", argv)
    cli.main()


def test_catalog_test_keeps_a_numeric_approved_model_id(monkeypatch, tmp_path):
    approved = {"models": [{"provider": "mock", "model": 5}]}

    _run_catalog_test(monkeypatch, tmp_path, approved)

    written = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    assert written["models"] == approved["models"]


def test_catalog_test_names_an_unusable_approved_provider(
    monkeypatch, tmp_path, capsys
):
    approved = {"models": [{"provider": ["x"], "model": "m"}]}

    with pytest.raises(SystemExit) as raised:
        _run_catalog_test(monkeypatch, tmp_path, approved)

    assert raised.value.code == 2
    assert "'provider' must be a string" in capsys.readouterr().err
