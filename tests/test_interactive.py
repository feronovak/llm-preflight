"""Interactive choices must describe the workload that is actually executed."""

import io
import json
import sys
from datetime import date
from pathlib import Path

import pytest

from llm_preflight import cli, mcp, reporting, retirements, runner
from llm_preflight import plan as planning
from llm_preflight.commands import catalog as catalog_commands
from llm_preflight.commands import common
from llm_preflight.contracts import check_contract


def mock_config(**overrides):
    return {
        "prompt": "Reply with ok.",
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
        "repetitions": 1,
        "warmups": 0,
        "request": {"retry": {"max_attempts": 1}},
        **overrides,
    }


def select(config, answers, **kwargs):
    responses = iter(answers)
    output = []
    result = common.interactive_selection(
        config,
        input_fn=lambda prompt: next(responses),
        output_fn=output.append,
        **kwargs,
    )
    return result, output


def test_never_stop_removes_the_saved_stop_rule():
    original = mock_config(stop_on="any-fail")
    result, output = select(original, ["all", "", "1", "4", "y"])
    config, _profiles = result

    assert "Stop on: never" in "\n".join(output)
    assert "stop_on" not in config
    assert original["stop_on"] == "any-fail"


def test_never_stop_also_clears_the_legacy_fail_fast_alias():
    original = mock_config(
        fail_fast=True,
        validation={"exact": "ok"},
        models=[
            {"provider": "mock", "model": "bad", "response": "wrong"},
            {"provider": "mock", "model": "good", "response": "ok"},
        ],
    )
    selected, _output = select(original, ["all", "", "1", "4", "y"])
    config, profiles = selected
    result = runner.run_benchmark(config, profile_selector=profiles)
    assert [model["model"] for model in result["models"]] == ["bad", "good"]
    assert original["fail_fast"] is True


def test_config_prompt_selection_removes_saved_profiles():
    original = mock_config(profiles="quick-migration-check")
    result, _output = select(original, ["all", "", "1", "1", "y"])
    config, profiles = result

    assert profiles is None
    assert planning.dry_run_plan(config, profiles)["tests"] == ["config prompt"]
    assert "profiles" not in config
    assert original["profiles"] == "quick-migration-check"


def test_preview_uses_the_shared_plan_and_shows_retirement_evidence(monkeypatch):
    plans = []
    original_plan = planning.dry_run_plan

    def plan(config, profiles, **kwargs):
        result = original_plan(config, profiles, today=date(2026, 10, 12), **kwargs)
        plans.append(result)
        return result

    monkeypatch.setattr(planning, "dry_run_plan", plan)
    result, output = select(
        mock_config(
            models=[{"provider": "anthropic", "model": "claude-3-haiku-20240307"}]
        ),
        ["all", "", "1", "1", "n"],
    )

    assert result is None
    assert len(plans) == 1
    assert plans[0]["retirements"]["decision"] == "fail"
    text = "\n".join(output)
    for line in reporting.format_dry_run_plan(plans[0]).splitlines()[1:]:
        assert line in text
    assert "retired" in text
    assert "Smoke eligibility:" in text
    assert "Pricing coverage:" in text


def test_plan_stage_refuses_a_credential_over_http_before_any_confirmation():
    model = {
        "provider": "openai_compatible",
        "model": "m",
        "base_url": "http://api.example.test/v1",
        "api_key_env": "CUSTOM_KEY",  # pragma: allowlist secret
    }
    with pytest.raises(ValueError, match="https.*api_key_env") as raised:
        select(mock_config(models=[model]), ["all", "", "1", "1", "y"])

    assert "Run paid benchmark" not in str(raised.value)


def test_preview_shows_limit_breach():
    result, output = select(
        mock_config(request={"retry": {"max_attempts": 2}}, max_requests=1),
        ["all", "", "1", "1", "r", ""],
    )

    assert result is None
    text = "\n".join(output)
    assert "Limits: max_requests 1" in text, text
    assert "Limit breach: possible requests " in text, text
    assert " exceed max_requests 1" in text


def test_run_plan_prints_the_expiry_notice(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.retirements.today_utc", lambda: date(2026, 11, 30)
    )
    monkeypatch.setattr(
        retirements,
        "PUBLIC_RETIREMENTS",
        {
            ("anthropic", "claude-3-haiku-20240307"): {
                "status": "active",
                "as_of": "2026-11-04",
                "source_url": "https://example.test/deprecations",
            }
        },
    )
    result, output = select(
        mock_config(
            models=[{"provider": "anthropic", "model": "claude-3-haiku-20240307"}]
        ),
        ["all", "", "1", "1", "n"],
    )
    assert result is None
    assert "valid until 2026-12-04 (4 days left)" in "\n".join(output)


def test_failed_fixtures_stop_before_execution_confirmation():
    prompts = []
    answers = iter(["all", "", "1", "1"])
    output = []

    def answer(prompt):
        prompts.append(prompt)
        return next(answers)

    config = mock_config(
        validation={"contains": "ing"},
        validation_fixtures=[
            {"name": "right", "response": "billing", "expect": "pass"},
            {"name": "wrong", "response": "shipping", "expect": "fail"},
        ],
    )
    with pytest.raises(ValueError, match="validation fixtures failed"):
        common.interactive_selection(config, input_fn=answer, output_fn=output.append)
    assert any("wrong" in line and "FAIL" in line for line in output)
    assert not any("Run " in prompt for prompt in prompts)


def test_mock_confirmation_describes_a_local_run():
    prompts = []
    answers = iter(["all", "", "1", "1", "n"])

    def answer(prompt):
        prompts.append(prompt)
        return next(answers)

    assert (
        common.interactive_selection(
            mock_config(), input_fn=answer, output_fn=lambda _: None
        )
        is None
    )
    assert prompts[-1] == "Run local mock benchmark? [y/N]: "


def test_shared_plan_formats_disabled_stop_as_never():
    plan = planning.dry_run_plan(mock_config())
    assert "Stop on: never" in reporting.format_dry_run_plan(plan)


def test_prepare_only_never_asks_for_retry_acceptance_or_execution():
    result, _output = select(
        mock_config(max_requests=1, request={"retry": {"max_attempts": 3}}),
        ["all", "", "1", "4"],
        prepare_only=True,
    )
    config, profiles = result
    assert config["_interactive_action"] == "preview"
    assert config["max_requests"] == 1
    assert planning.dry_run_plan(config, profiles)["possible_requests"] == 3


def test_workflow_defaults_to_preview():
    result, output = select(mock_config(), ["all", "", "1", "4", ""], workflow=True)
    assert result[0]["_interactive_action"] == "preview"
    assert "preview" in "\n".join(output).lower()


def test_paid_work_requires_action_and_separate_confirmation():
    prompts = []
    answers = iter(["all", "", "1", "1", "r", "n"])
    result = common.interactive_selection(
        mock_config(models=[{"provider": "openai", "model": "gpt-5.5"}]),
        input_fn=lambda prompt: (prompts.append(prompt), next(answers))[1],
        output_fn=lambda _: None,
        workflow=True,
    )
    assert result is None
    assert prompts[-1] == "Run paid benchmark? [y/N]: "
    assert "Next action" in prompts[-2]


def test_export_plan_preserves_retry_bounds_without_authorizing_a_run(tmp_path):
    target = tmp_path / "plan.json"
    result, _output = select(
        mock_config(max_requests=1, request={"retry": {"max_attempts": 3}}),
        ["all", "", "1", "4", "x", str(target), "p"],
        workflow=True,
    )
    plan = json.loads(target.read_text())
    assert plan["requests"] == 1
    assert plan["possible_requests"] == 3
    assert plan["retry_max_attempts"] == 3
    assert result[0]["max_requests"] == 1
    assert result[0]["_interactive_action"] == "preview"


def test_save_config_redacts_secrets_preserves_references_and_prints_command(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(common, "display_command", lambda: "llm-preflight")
    target = tmp_path / "selected config.json"
    config = mock_config(
        env_file=".env.private", _source_config_path=str(tmp_path / "source.json")
    )
    config["models"][0].update(
        api_key="private-credential",
        api_key_env="MY_KEY",
        headers={"X-Trace": "private-header"},
    )
    result, output = select(
        config, ["all", "", "1", "4", "s", str(target), "p"], workflow=True
    )
    saved = json.loads(target.read_text())
    assert "private-credential" not in target.read_text()
    assert "private-header" not in target.read_text()
    assert saved["models"][0]["api_key_env"] == "MY_KEY"
    assert saved["env_file"] == ".env.private"
    assert not any(key.startswith("_") for key in saved)
    assert planning.dry_run_plan(saved)["tests"] == ["config prompt"]
    assert f"llm-preflight '{target}' --dry-run --no-env-file" in "\n".join(output)
    assert result[0]["models"][0]["api_key"] == "private-credential"


def test_export_refuses_overwrite_and_recovers_at_the_action_menu(tmp_path):
    target = tmp_path / "keep.json"
    target.write_text("keep")
    result, output = select(
        mock_config(), ["all", "", "1", "4", "x", str(target), "q"], workflow=True
    )
    assert result is None
    assert target.read_text() == "keep"
    assert "refusing to overwrite" in "\n".join(output)


def test_saved_config_with_prompt_file_reloads(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "display_command", lambda: "llm-preflight")
    (tmp_path / "ask.txt").write_text("hello from file", encoding="utf-8")
    source = tmp_path / "source.json"
    source.write_text(
        json.dumps(
            {
                "prompts": [{"name": "ask", "prompt_file": "ask.txt"}],
                "models": [{"provider": "mock", "model": "local", "response": "ok"}],
                "repetitions": 1,
                "warmups": 0,
            }
        ),
        encoding="utf-8",
    )
    config = runner.load_config(source)
    config["_source_config_path"] = str(source)
    target = tmp_path / "saved.json"
    select(config, ["all", "all", "1", "4", "s", str(target), "p"], workflow=True)
    reloaded = runner.load_config(target)
    assert reloaded["prompts"] == [{"name": "ask", "prompt": "hello from file"}]


@pytest.mark.parametrize("scope", ["top", "prompt", "tool"])
def test_saved_config_preserves_schema_property_names_and_constraints(tmp_path, scope):
    schema = {
        "type": "object",
        "properties": {
            "password": {"type": "string"},
            "_private": {"type": "integer", "minimum": 1},
        },
        "required": ["password", "_private"],
        "additionalProperties": False,
    }
    config = mock_config()
    if scope == "tool":
        schema["properties"]["_private"] = {"type": "integer"}
        config["tools"] = [
            {"name": "example", "description": "Synthetic input", "parameters": schema}
        ]
    else:
        contract = {
            "validation": {"json_schema": schema},
            "validation_fixtures": [
                {
                    "name": "positive",
                    "response": '{"password":"synthetic","_private":1}',
                    "expect": "pass",
                },
                {
                    "name": "negative",
                    "response": '{"password":"synthetic","_private":0}',
                    "expect": "fail",
                },
            ],
        }
        if scope == "prompt":
            config["prompts"] = [
                {"name": "custom", "prompt": "Synthetic input", **contract}
            ]
        else:
            config.update(contract)
    target = tmp_path / "saved.json"
    select(
        config,
        ["all", "custom" if scope == "prompt" else "", "1", "4", "s", str(target), "p"],
        workflow=True,
    )
    saved = json.loads(target.read_text())
    runner.validate_config_validations(saved)
    if scope == "tool":
        assert saved["tools"] == config["tools"]
    else:
        original_scope = config["prompts"][0] if scope == "prompt" else config
        saved_scope = saved["prompts"][0] if scope == "prompt" else saved
        assert saved_scope["validation"] == original_scope["validation"]
        assert (
            saved_scope["validation_fixtures"] == original_scope["validation_fixtures"]
        )
        assert check_contract(saved)["ok"] is True


def test_config_export_refuses_to_change_secret_shaped_contract_values(tmp_path):
    target = tmp_path / "saved.json"
    _result, output = select(
        mock_config(validation={"exact": "sk-synthetic-secret"}),
        ["all", "", "1", "4", "s", str(target), "p"],
        workflow=True,
    )
    assert not target.exists()
    assert "redaction would change the contract" in "\n".join(output)
    assert "sk-synthetic-secret" not in "\n".join(output)


def test_failed_fixtures_allow_preview_but_refuse_the_run_action():
    config = mock_config(
        validation={"exact": "ok"},
        validation_fixtures=[
            {"name": "positive", "response": "ok", "expect": "pass"},
            {"name": "negative", "response": "ok", "expect": "fail"},
        ],
    )
    result, output = select(config, ["all", "", "1", "1", "r", "p"], workflow=True)
    assert result[0]["_interactive_action"] == "preview"
    assert "Cannot run: validation fixtures failed" in "\n".join(output)


def test_main_interactive_dry_run_is_plain_and_never_executes(
    monkeypatch, tmp_path, capsys
):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(mock_config()))
    answers = iter(["all", "", "1", "4"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark",
        lambda *a, **kw: pytest.fail("unexpected benchmark"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(path), "--interactive", "--dry-run", "--no-env-file"],
    )
    cli.main()
    output = capsys.readouterr().out
    assert output.count("Requests: 1 nominal; up to 1 with 1 attempts") == 1
    assert "\x1b[" not in output


@pytest.mark.parametrize(
    "answers, expected",
    [
        (["99", "all", "", "1", "4", "p"], "invalid selection"),
        (["unknown-provider", "all", "", "1", "4", "p"], "matched no models"),
        (["all", "missing-test", "", "1", "4", "p"], "unknown"),
        (["all", "", "bad", "0", "2", "4", "p"], "positive integer"),
        (["all", "", "1", "invalid", "4", "p"], "stop mode"),
    ],
)
def test_invalid_answers_are_corrected_in_place(answers, expected):
    result, output = select(mock_config(), answers, workflow=True)
    assert result[0]["_interactive_action"] == "preview"
    assert expected in "\n".join(output)


@pytest.mark.parametrize(
    "answers",
    [
        ["q"],
        ["all", "q"],
        ["all", "", "q"],
        ["all", "", "1", "q"],
        ["all", "", "1", "4", "q"],
        ["all", "", "1", "4", "r", "q"],
    ],
)
def test_cancel_at_each_stage_returns_without_execution(answers):
    result, output = select(mock_config(), answers, workflow=True)
    assert result is None
    assert "Cancelled." in "\n".join(output)


def test_back_edits_the_previous_choice_and_keeps_models():
    config = mock_config(
        models=[
            {"provider": "mock", "model": "one"},
            {"provider": "mock", "model": "two"},
        ]
    )
    result, _output = select(
        config, ["2", "agent-smoke", "back", "", "2", "4", "p"], workflow=True
    )
    selected, profiles = result
    assert [model["model"] for model in selected["models"]] == ["two"]
    assert profiles is None
    assert selected["repetitions"] == 2


def test_model_search_keeps_original_numbers_and_reports_selected_count():
    config = mock_config(
        models=[
            {"provider": "mock", "model": "one"},
            {"provider": "mock", "model": "two"},
        ]
    )
    result, output = select(
        config, ["search two", "2", "", "1", "4", "p"], workflow=True
    )
    assert [model["model"] for model in result[0]["models"]] == ["two"]
    assert "  2. mock: two" in output
    assert "Selected models: 1 of 2" in output


def test_save_elsewhere_preserves_source_directory_policy(tmp_path):
    target = tmp_path / "elsewhere" / "config.json"
    result, output = select(
        mock_config(
            _source_config_path=str(tmp_path / "source.json"), env_file=".env.private"
        ),
        ["all", "", "1", "4", "s", str(target), "q"],
        workflow=True,
    )
    assert result is None
    assert not target.exists()
    assert "preserve relative file references" in "\n".join(output)


def test_empty_comma_selection_cannot_prepare_an_empty_workload():
    result, output = select(
        mock_config(), [",,", "all", "", "1", "4", "p"], workflow=True
    )
    assert len(result[0]["models"]) == 1
    assert "choose at least one model" in "\n".join(output)


def test_interactive_output_redacts_secret_shaped_model_names():
    result, output = select(
        mock_config(models=[{"provider": "mock", "model": "sk-synthetic-secret"}]),
        ["all", "", "1", "4", "p"],
        workflow=True,
    )
    assert result[0]["models"][0]["model"] == "sk-synthetic-secret"
    assert "sk-synthetic-secret" not in "\n".join(output)
    assert "[REDACTED]" in "\n".join(output)


def test_interactive_json_preview_keeps_stdout_machine_readable(
    monkeypatch, tmp_path, capsys
):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(mock_config()))
    answers = iter(["all", "", "1", "4"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(path),
            "--interactive",
            "--dry-run",
            "--json",
            "--no-env-file",
        ],
    )
    cli.main()
    captured = capsys.readouterr()
    plan = json.loads(captured.out)
    assert plan["tests"] == ["config prompt"]
    assert plan["stop_on"] == "none"
    assert "Select models" in captured.err
    assert "\x1b[" not in captured.err


@pytest.mark.parametrize(
    "answers, dry_run",
    [
        (["all", "", "1", "4"], True),
        (["all", "", "1", "4", "p"], False),
        (["q"], False),
        (["all", "", "1", "4", "r", "y"], False),
    ],
)
def test_configured_mock_preview_cancel_and_run_do_not_read_env_files(
    monkeypatch, tmp_path, answers, dry_run
):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(mock_config(env_file=".env.private")))
    responses = iter(answers)
    monkeypatch.setattr("builtins.input", lambda _: next(responses))
    monkeypatch.setattr(
        "llm_preflight.env.load_env_file",
        lambda _: pytest.fail("unexpected env file read"),
    )
    argv = ["llm-preflight", str(path), "--interactive", "--no-save"]
    if dry_run:
        argv.append("--dry-run")
    monkeypatch.setattr(sys, "argv", argv)
    try:
        cli.main()
    except SystemExit as exc:
        assert exc.code == 3  # Mock evidence stays inconclusive.


def test_interactive_saved_mock_result_prints_existing_report_paths_and_command(
    monkeypatch, tmp_path, capsys
):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(mock_config()))
    answers = iter(["all", "", "1", "4", "r", "y"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(path),
            "--interactive",
            "--output-dir",
            str(tmp_path / "results"),
            "--no-env-file",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 3
    output = capsys.readouterr()
    saved = next((tmp_path / "results").glob("*.json"))
    assert saved.with_suffix(".md").exists()
    assert saved.with_suffix(".summary.md").exists()
    assert f"Saved report to {saved.with_suffix('.md')}" in output.err
    assert f"Saved decision summary to {saved.with_suffix('.summary.md')}" in output.err
    assert f"llm-preflight report {saved}" in output.err
    assert "inconclusive" in output.out.lower()


def test_edit_keeps_valid_choices_when_the_user_accepts_them_again():
    config = mock_config(
        models=[
            {"provider": "mock", "model": "one"},
            {"provider": "mock", "model": "two"},
        ]
    )
    result, _output = select(
        config,
        ["2", "agent-smoke", "2", "4", "e", "", "keep", "", "", "p"],
        workflow=True,
    )
    selected, profiles = result
    assert [model["model"] for model in selected["models"]] == ["two"]
    assert profiles == "agent-smoke"
    assert selected["suite_repetitions"] == 2
    assert "stop_on" not in selected


def test_interrupt_after_export_reports_that_saved_exports_are_kept(
    monkeypatch, tmp_path, capsys
):
    path = tmp_path / "config.json"
    target = tmp_path / "selected.json"
    path.write_text(json.dumps(mock_config()))
    answers = iter(["all", "", "1", "4", "s", str(target)])

    def answer(_prompt):
        try:
            return next(answers)
        except StopIteration:
            raise KeyboardInterrupt from None

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(path), "--interactive"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 130
    assert target.exists()
    assert "saved exports were kept" in capsys.readouterr().err


def test_exported_selection_has_identical_cli_and_mcp_plan(tmp_path):
    selected, _output = select(
        mock_config(
            profiles="agent-smoke",
            stop_on="any-fail",
            models=[
                {"provider": "mock", "model": "one", "response": "ok"},
                {"provider": "mock", "model": "two", "response": "ok"},
            ],
            request={"retry": {"max_attempts": 3}},
        ),
        ["2", "", "2", "4"],
        prepare_only=True,
    )
    config, profiles = selected
    target = tmp_path / "selected.json"
    common.write_json(
        target, {key: value for key, value in config.items() if not key.startswith("_")}
    )
    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "dry_run_plan", "arguments": {"config": target.name}},
        },
        tmp_path,
    )
    assert response["result"]["isError"] is False
    remote = response["result"]["structuredContent"]
    local = planning.dry_run_plan(config, profiles)
    for field, value in planning.dry_run_output(local).items():
        assert remote[field] == value, field
    assert local["tests"] == ["config prompt"]
    assert local["stop_on"] == "none"
    assert local["requests"] == 2
    assert local["possible_requests"] == 6


def test_strict_stale_pricing_is_visible_and_cannot_run():
    result, output = select(
        mock_config(
            require_current_pricing=True,
            models=[
                {
                    "provider": "openai_compatible",
                    "model": "synthetic-priced",
                    "base_url": "https://api.example.com/v1",
                    "input_cost_per_million": 1,
                    "output_cost_per_million": 2,
                    "pricing_metadata": {"source": "custom", "as_of": "2000-01-01"},
                }
            ],
        ),
        ["all", "", "1", "1", "r"],
        workflow=True,
    )
    assert result is None
    text = "\n".join(output)
    assert "stale" in text
    assert "Cannot run this plan" in text


def test_unknown_price_stays_unavailable_in_the_interactive_preview():
    _result, output = select(
        mock_config(
            models=[
                {
                    "provider": "openai_compatible",
                    "model": "synthetic-unpriced",
                    "base_url": "https://api.example.com/v1",
                }
            ]
        ),
        ["all", "", "1", "4"],
        prepare_only=True,
    )
    assert "Cost: unavailable" in output
    assert "unknown" in "\n".join(output)


def test_live_consent_precedes_environment_read_and_passes_exact_selection(
    monkeypatch, tmp_path
):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            mock_config(
                stop_on="any-fail",
                profiles="agent-smoke",
                models=[{"provider": "anthropic", "model": "claude-sonnet-5-5"}],
            )
        )
    )
    answers = iter(["all", "", "2", "4", "r", "y"])
    events = []

    def answer(prompt):
        value = next(answers)
        if prompt == "Run paid benchmark? [y/N]: ":
            events.append(("confirm", value))
        return value

    def run(config, **kwargs):
        events.append(("run", config, kwargs["profile_selector"]))
        raise ValueError("synthetic execution sentinel")

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(
        "llm_preflight.env.load_env_file", lambda _: events.append(("env",))
    )
    monkeypatch.setattr("llm_preflight.runner.run_benchmark", run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(path),
            "--interactive",
            "--no-save",
            "--output-dir",
            str(tmp_path / "results"),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert [event[0] for event in events] == ["confirm", "env", "run"]
    assert events[-1][1]["repetitions"] == 2
    assert "stop_on" not in events[-1][1]
    assert "profiles" not in events[-1][1]
    assert events[-1][2] is None


def test_main_preview_action_cannot_reach_the_benchmark(monkeypatch, tmp_path, capsys):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(mock_config()))
    answers = iter(["all", "", "1", "4", "p"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark",
        lambda *a, **kw: pytest.fail("preview reached benchmark"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(path), "--interactive", "--json", "--no-env-file"],
    )
    cli.main()
    assert json.loads(capsys.readouterr().out)["tests"] == ["config prompt"]


def test_main_preview_with_a_limit_breach_shows_it_and_exits_zero(
    monkeypatch, tmp_path, capsys
):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(mock_config(request={"retry": {"max_attempts": 2}}, max_requests=1))
    )
    answers = iter(["all", "", "1", "4", "p"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(path), "--interactive", "--json", "--no-env-file"],
    )
    cli.main()
    limits = json.loads(capsys.readouterr().out)["budget_limits"]
    assert limits["violations"] == ["possible requests 2 exceed max_requests 1"]


def test_interactive_preview_records_a_receipt_even_on_a_limit_breach(
    monkeypatch, tmp_path, capsys
):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(mock_config(request={"retry": {"max_attempts": 2}}, max_requests=1))
    )
    receipt = tmp_path / "receipt.json"
    answers = iter(["all", "", "1", "4", "p"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(path),
            "--interactive",
            "--dry-run",
            "--json",
            "--no-env-file",
            "--approval-receipt",
            str(receipt),
            "--approval-note",
            "reviewed",
            "--approval-expires-at",
            "2099-01-01T00:00:00+00:00",
        ],
    )
    cli.main()
    assert receipt.exists()
    payload = json.loads(capsys.readouterr().out)
    assert payload["plan"]["budget_limits"]["violations"]


def test_main_mock_json_contains_one_result_with_progress_on_stderr(
    monkeypatch, tmp_path, capsys
):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(mock_config()))
    answers = iter(["all", "", "1", "4", "r", "y"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(path),
            "--interactive",
            "--json",
            "--no-env-file",
            "--no-save",
            "--output-dir",
            str(tmp_path / "results"),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 3
    output = capsys.readouterr()
    assert json.loads(output.out)["decision"]["state"] == "inconclusive"
    assert "Run local mock benchmark?" in output.err
    assert "API OK" in output.err


@pytest.mark.parametrize("dry_run", [True, False])
def test_watch_interactive_json_preview_is_one_document(
    monkeypatch, tmp_path, capsys, dry_run
):
    watch = tmp_path / "watch.json"
    approved = tmp_path / "approved.json"
    watch.write_text(json.dumps(mock_config()))
    approved.write_text('{"models": []}')
    answers = ["all", "", "", "n", "1", "4"] + ([] if dry_run else ["p"])
    responses = iter(answers)
    monkeypatch.setattr("builtins.input", lambda _: next(responses))
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark",
        lambda *a, **kw: pytest.fail("preview executed"),
    )
    argv = [
        str(watch),
        "--against",
        str(approved),
        "--interactive",
        "--json",
        "--no-env-file",
    ]
    if dry_run:
        argv.append("--dry-run")
    catalog_commands._watch_new_main(argv)
    captured = capsys.readouterr()
    plan = json.loads(captured.out)
    assert plan["tests"] == ["config prompt"]
    assert plan["possible_requests"] == 1
    assert "Choose models to try" in captured.err
    assert "Run Plan" in captured.err
    assert "\x1b[" not in captured.err


def test_watch_interactive_config_export_keeps_relative_file_directory(
    monkeypatch, tmp_path, capsys
):
    watch = tmp_path / "watch.json"
    approved = tmp_path / "approved.json"
    watch.write_text(json.dumps(mock_config(env_file=".env.private")))
    approved.write_text('{"models": []}')
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    target = elsewhere / "saved.json"
    responses = iter(["all", "", "", "n", "1", "4", "s", str(target), "q"])
    monkeypatch.setattr("builtins.input", lambda _: next(responses))
    catalog_commands._watch_new_main(
        [str(watch), "--against", str(approved), "--interactive", "--no-env-file"]
    )
    assert not target.exists()
    assert "preserve relative file references" in capsys.readouterr().out


@pytest.mark.parametrize("approve", [False, True])
def test_watch_interactive_json_keeps_approval_prompts_off_stdout(
    monkeypatch, tmp_path, capsys, approve
):
    watch = tmp_path / "watch.json"
    approved = tmp_path / "approved.json"
    watch.write_text(json.dumps(mock_config()))
    approved.write_text('{"models": []}')
    # Synthetic passing evidence exercises the approval UI without provider work.
    result = {
        "run_id": "synthetic",
        "decision": {"state": "pass"},
        "models": [{"provider": "mock", "model": "local", "summary": {"failed": 0}}],
    }
    monkeypatch.setattr("llm_preflight.runner.run_benchmark", lambda *a, **kw: result)
    saved = tmp_path / "result.json"

    def save(payload, _directory):
        saved.write_text(json.dumps(payload))
        return saved

    monkeypatch.setattr("llm_preflight.runner.save_result", save)
    approved_calls = []

    def approval(argv):
        approved_calls.append(argv)
        print("Synthetic approval completed")

    monkeypatch.setattr(catalog_commands, "_approve_model_main", approval)
    answers = ["all", "", "", "n", "1", "4", "r", "y"]
    answers.extend(["1", "y"] if approve else [""])
    responses = iter(answers)
    monkeypatch.setattr("builtins.input", lambda _: next(responses))
    catalog_commands._watch_new_main(
        [
            str(watch),
            "--against",
            str(approved),
            "--interactive",
            "--json",
            "--no-env-file",
            "--output-dir",
            str(tmp_path / "results"),
        ]
    )
    captured = capsys.readouterr()
    assert json.loads(captured.out) == result
    assert "Passing candidates" in captured.err
    assert "Approve a candidate" in captured.err
    assert bool(approved_calls) is approve
    if approve:
        assert "Synthetic approval completed" in captured.err


def test_preview_shows_ignored_owner_price():
    _, output = select(
        mock_config(
            models=[
                {
                    "provider": "openai",
                    "model": "gpt-4.1",
                    "cached_input_cost_per_million": 0.9,
                }
            ]
        ),
        ["all", "", "1", "1", "n"],
    )
    assert "owner cached_input_cost_per_million 0.9 ignored" in "\n".join(output)


def test_chooser_labels_entries_sharing_a_model():
    config = mock_config(
        models=[
            {"provider": "mock", "model": "same-id", "name": "route-a"},
            {"provider": "mock", "model": "same-id", "name": "route-b"},
            {"provider": "mock", "model": "solo", "name": "custom"},
        ]
    )

    _result, output = select(config, ["all", "", "1", "4", "n"])

    text = "\n".join(output)
    assert "mock: same-id (route-a)" in text
    assert "mock: same-id (route-b)" in text
    assert "mock: solo" in text
    assert "solo (custom)" not in text


def test_approve_offer_leaves_out_entries_sharing_a_model(tmp_path):
    def entry(model, name):
        return {
            "provider": "mock",
            "model": model,
            "name": name,
            "summary": {"requests": 1, "failed": 0},
            "samples": [{"valid_output": True}],
        }

    result = {
        "decision": {"state": "pass"},
        "models": [
            entry("same-id", "route-a"),
            entry("same-id", "route-b"),
            entry("solo", "solo"),
        ],
    }
    approved = tmp_path / "approved.json"
    output = []

    catalog_commands.interactive_promote_models(
        result,
        tmp_path / "result.json",
        approved,
        input_fn=lambda prompt: "",
        output_fn=output.append,
    )

    assert output == [
        (
            "Not offered (entries share a provider and model): "
            "mock:same-id (route-a), mock:same-id (route-b); "
            f"add one to {approved} by hand"
        ),
        "Passing models available to add to permanent approved tests:",
        "  1. mock:solo",
    ]
    assert not approved.exists()


@pytest.mark.parametrize("saved", [None, True, False, "failures"])
def test_interactive_run_follows_the_config_save_responses(saved):
    overrides = {} if saved is None else {"save_responses": saved}
    result, output = select(mock_config(**overrides), ["all", "", "1", "4", "y"])
    config, _profiles = result

    assert config.get("save_responses") == saved
    expected = f"Saved responses: {False if saved is None else saved}"
    assert any(expected in line for line in output)


def test_interactive_run_without_save_responses_keeps_only_the_preview(
    monkeypatch, tmp_path
):
    config = tmp_path / "fail.json"
    config.write_text(
        json.dumps(
            mock_config(
                models=[
                    {
                        "provider": "mock",
                        "model": "local",
                        "response": "PRIVATE-CUSTOMER-DATA wrong",
                    }
                ],
                validation={"exact": "ok"},
            )
        ),
        encoding="utf-8",
    )
    results = tmp_path / "res"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO("all\n\n\n4\nr\ny\n"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(config),
            "--interactive",
            "--no-env-file",
            "--output-dir",
            str(results),
        ],
    )

    with pytest.raises(SystemExit):
        cli.main()

    saved = [json.loads(path.read_text()) for path in results.rglob("*.json")]
    samples = [
        sample
        for document in saved
        for model in document.get("models", [])
        for sample in model.get("samples", [])
    ]
    assert samples
    assert all("response" not in sample for sample in samples)
    assert any("PRIVATE-CUSTOMER-DATA" in s["response_preview"] for s in samples)


def test_interactive_preview_reads_the_models_data_file(monkeypatch, tmp_path, capsys):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(mock_config()))
    data = tmp_path / "models.json"
    data.write_text(json.dumps({"schema_version": 1}))
    responses = iter(["all", "", "1", "4"])
    monkeypatch.setattr("builtins.input", lambda _: next(responses))
    argv = ["llm-preflight", str(path), "--interactive", "--dry-run", "--json"]
    monkeypatch.setattr(sys, "argv", [*argv, "--models-data", str(data)])

    cli.main()

    assert json.loads(capsys.readouterr().out)["models_data"] == str(data)


def test_interactive_end_of_input_without_a_terminal_exits_2(
    monkeypatch, tmp_path, capsys
):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(mock_config()))
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(path), "--interactive", "--no-env-file"]
    )

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "run it in a terminal" in err
    assert "saved exports were kept" in err


def _approve_after_a_passing_run(monkeypatch, tmp_path, at_the_offer):
    """An interactive run that passes, then `at_the_offer` answers the offer."""
    path = tmp_path / "config.json"
    path.write_text(json.dumps(mock_config()))
    approved = tmp_path / "approved.json"
    answers = iter(["all", "", "1", "4", "r", "y"])

    def answer(_prompt=""):
        reply = next(answers, None)
        return at_the_offer() if reply is None else reply

    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr("builtins.input", answer)
    # A mock run is inconclusive; only a passing run makes the offer.
    monkeypatch.setattr(common, "result_exit_code", lambda result: 0)
    argv = ["llm-preflight", str(path), "--interactive", "--no-env-file"]
    argv += ["--output-dir", str(tmp_path / "results")]
    monkeypatch.setattr(sys, "argv", [*argv, "--approve-to", str(approved)])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert not approved.exists()
    assert list((tmp_path / "results").glob("*.json"))
    return exc.value.code


def _end_of_input():
    raise EOFError


def _interrupt():
    raise KeyboardInterrupt


def _closed_stdin():
    """Answer as usual, then leave the next prompt without a stdin."""
    sys.stdin = None
    return "1"


@pytest.mark.parametrize("at_the_offer", [_end_of_input, _closed_stdin])
def test_approval_offer_without_a_terminal_exits_2(
    monkeypatch, tmp_path, capsys, at_the_offer
):
    assert _approve_after_a_passing_run(monkeypatch, tmp_path, at_the_offer) == 2

    err = capsys.readouterr().err
    assert "stdin is not a terminal" in err
    assert "the result was saved" in err
    assert "models approve PROVIDER:MODEL --from" in err


def test_approval_offer_interrupted_exits_130(monkeypatch, tmp_path, capsys):
    assert _approve_after_a_passing_run(monkeypatch, tmp_path, _interrupt) == 130

    assert "Approval cancelled; the result was saved" in capsys.readouterr().err


@pytest.mark.parametrize(
    "content",
    [
        [],
        {"models": 1},
        {"models": [1]},
        {"models": [{}]},
        {"models": [{"provider": ["x"], "model": "m"}]},
    ],
)
def test_approve_to_a_wrong_shaped_file_exits_2_and_names_the_result(
    monkeypatch, tmp_path, capsys, content
):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(mock_config()))
    target = tmp_path / "approved.json"
    target.write_text(json.dumps(content))
    answers = iter(["all", "", "1", "4", "r", "y"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    # A mock run is inconclusive; only a passing run reads the approved file.
    monkeypatch.setattr(common, "result_exit_code", lambda result: 0)
    argv = ["llm-preflight", str(path), "--interactive", "--no-env-file"]
    argv += ["--output-dir", str(tmp_path / "results")]
    monkeypatch.setattr(sys, "argv", [*argv, "--approve-to", str(target)])

    with pytest.raises(SystemExit) as raised:
        cli.main()

    err = capsys.readouterr().err
    assert raised.value.code == 2
    assert err.count("error:") == 1
    assert "the result was saved to" in err
    assert json.loads(target.read_text()) == content


@pytest.mark.parametrize(
    "make_unreadable",
    [lambda path: path.write_text("[" * 100_000), Path.mkdir],
    ids=["nested", "directory"],
)
def test_approve_to_an_unreadable_file_exits_2_and_names_the_result(
    monkeypatch, tmp_path, capsys, make_unreadable
):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(mock_config()))
    target = tmp_path / "approved.json"
    make_unreadable(target)
    answers = iter(["all", "", "1", "4", "r", "y"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    monkeypatch.setattr(common, "result_exit_code", lambda result: 0)
    argv = ["llm-preflight", str(path), "--interactive", "--no-env-file"]
    argv += ["--output-dir", str(tmp_path / "results")]
    monkeypatch.setattr(sys, "argv", [*argv, "--approve-to", str(target)])

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 2
    assert "the result was saved to" in capsys.readouterr().err


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_interactive_refuses_a_numeric_model_id_in_the_run_plan(
    monkeypatch, tmp_path, capsys, extra
):
    config = mock_config()
    config["models"] = [{**config["models"][0], "model": 1}]
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    answers = iter(["all", "", "1", "4"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    argv = ["llm-preflight", str(path), "--interactive", "--no-env-file", *extra]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 2
    assert "'model' must be a string" in capsys.readouterr().err
