"""Which mode and which error wins when the arguments ask for more than one."""

import contextlib
import json
import sys

import pytest

from llm_preflight import cli

MIGRATION_SELECTION = "--migration-check cannot be combined with --tests or --prompt"
TWO_SELECTIONS = "--tests cannot be combined with --prompt"
BOTH = ["--tests", "a", "--prompt", "b"]

# The arguments, and the text that wins: an error, or what the winning mode prints.
CASES = (
    # `_check_arguments` rows, before anything is read.
    (
        ["--require-fresh-data", "--to", "m"],
        "--require-fresh-data needs --pricing-check",
    ),
    (["--to", "m", "--all"], "--to requires --audit-source"),
    (["--all", "--trust-result-routes"], "--all requires --audit-source"),
    (
        ["--trust-result-routes", "--no-env-file", "--env-file", "e"],
        "--trust-result-routes requires --replay",
    ),
    (
        ["--approval-note", "n", "--replace-approval-receipt"],
        "--approval-note and --approval-expires-at require --approval-receipt",
    ),
    # `--diff`, then loading, each before any exclusion.
    (
        ["--diff", "gone.json", "gone.json", "--migration-check", "--quick", "q"],
        "gone.json",
    ),
    (
        ["--quick", "q", "--migration-check", *BOTH],
        "--migration-check requires a benchmark configuration",
    ),
    (["--quick", "q", *BOTH], "--quick requires --models"),
    (["--replay", "gone.json", *BOTH], "gone.json"),
    (["gone.json", *BOTH], "gone.json"),
    (BOTH, "config is required unless"),
    (["config.json", "--env", "nope", *BOTH], "nope"),
    # `--change-plan` runs before the exclusions.
    (["config.json", "--change-plan=HEAD", *BOTH], "Changed files: 0"),
    # The exclusions, in order, before any mode.
    (["config.json", "--migration-check", *BOTH], MIGRATION_SELECTION),
    (["config.json", "--contract-check", *BOTH], TWO_SELECTIONS),
    (
        ["config.json", "--contract-check", "--migration-check"],
        "--contract-check cannot be combined with --tests or --migration-check",
    ),
    # The modes, in order.
    (
        ["config.json", "--contract-check", "--doctor"],
        "--contract-check requires validation_fixtures",
    ),
    (["config.json", "--doctor", "--pricing-check"], "Doctor: ok."),
    (["config.json", "--pricing-check", "--catalog"], '"summary"'),
    (["config.json", "--catalog", "--dry-run"], '"provider": "mock"'),
    (["config.json", "--dry-run", "--no-save"], "=== RUN PLAN ==="),
    # `gate` shares the selection rows.
    (
        ["gate", "--records", "r", "--migration-check", *BOTH],
        MIGRATION_SELECTION,
    ),
    (["gate", "--records", "r", *BOTH], TWO_SELECTIONS),
)


@pytest.mark.parametrize(("argv", "wins"), CASES)
def test_mode_errors_keep_their_order(argv, wins, tmp_path, monkeypatch, capsys):
    config = {
        "prompt": "Reply with ok.",
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
    }
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "llm_preflight.commands.run.git_change_plan",
        lambda *_: {"changed_files": [], "triggers": [], "plan_incomplete": False},
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])

    with contextlib.suppress(SystemExit):
        cli.main()

    shown = capsys.readouterr()
    assert wins in shown.out + shown.err
