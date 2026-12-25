"""Help and usage output of the CLI parsers."""

import sys

import pytest

from llm_preflight import cli


def _run_cli(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    code = 0
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_models_help_prints_usage_and_exits_zero(monkeypatch, capsys):
    code, out, _ = _run_cli(monkeypatch, capsys, "models", "--help")

    assert code == 0
    assert "approve" in out and "remove" in out


def test_mcp_help_prints_mcp_usage(monkeypatch, capsys):
    code, out, _ = _run_cli(monkeypatch, capsys, "mcp", "--help")

    assert code == 0
    assert "--workspace" in out
    assert "Local LLM Preflight MCP server" in out


def test_top_level_help_lists_subcommands(monkeypatch, capsys):
    _, out, _ = _run_cli(monkeypatch, capsys, "--help")

    for name in (
        "init",
        "catalog",
        "models",
        "migrate",
        "report",
        "attest",
        "verify",
        "gate",
        "canary",
        "draft-contract",
        "retirement-pr",
        "pricing-refresh",
        "mcp",
    ):
        assert f"\n  {name} " in out


@pytest.mark.parametrize(
    ("argv", "prog"),
    [
        (("catalog", "refresh", "--help"), "llm-preflight catalog refresh"),
        (("models", "approve", "--help"), "llm-preflight models approve"),
        (("models", "remove", "--help"), "llm-preflight models remove"),
    ],
)
def test_subcommand_help_names_the_subcommand(monkeypatch, capsys, argv, prog):
    code, out, _ = _run_cli(monkeypatch, capsys, *argv)

    assert code == 0
    assert out.startswith(f"usage: {prog} ")


def test_usage_error_is_one_line_plus_help_hint(monkeypatch, capsys):
    code, out, err = _run_cli(monkeypatch, capsys, "--quick", "hi")

    assert code == 2
    assert out == ""
    assert err.splitlines() == [
        "llm-preflight: error: --quick requires --models",
        "run llm-preflight --help for usage",
    ]


def test_subcommand_usage_error_names_the_subcommand(monkeypatch, capsys):
    code, _, err = _run_cli(monkeypatch, capsys, "models", "approve")

    assert code == 2
    assert not err.startswith("usage:")
    lines = err.splitlines()
    assert len(lines) == 2
    assert lines[1] == "run llm-preflight models approve --help for usage"


def test_bare_models_is_a_one_line_error_with_a_hint(monkeypatch, capsys):
    code, _, err = _run_cli(monkeypatch, capsys, "models")

    assert code == 2
    lines = err.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("llm-preflight models: error: models command requires")
    assert lines[1] == "run llm-preflight models --help for usage"


@pytest.mark.parametrize("name", ["report", "watch-new"])
def test_standalone_parsers_hint_at_their_own_help(monkeypatch, capsys, name):
    code, _, err = _run_cli(monkeypatch, capsys, name)

    assert code == 2
    assert err.splitlines()[-1] == f"run llm-preflight {name} --help for usage"


def test_attest_epilog_does_not_claim_signing(monkeypatch, capsys):
    _, out, _ = _run_cli(monkeypatch, capsys, "--help")

    assert "signed-off" not in out
    assert "in-toto" in out


def test_change_plan_that_swallows_the_config_says_so(monkeypatch, tmp_path, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text("{}", encoding="utf-8")

    code, _, err = _run_cli(monkeypatch, capsys, "--change-plan", str(config))

    assert code == 2
    assert "--change-plan takes an optional REF" in err
    assert "--change-plan=REF" in err
    assert "config is required unless" not in err


def test_change_plan_without_a_config_names_the_argument(monkeypatch, capsys):
    code, _, err = _run_cli(monkeypatch, capsys, "--change-plan")

    assert code == 2
    assert (
        "--change-plan needs a benchmark config: llm-preflight CONFIG --change-plan [REF]"
        in err
    )


@pytest.mark.parametrize("words", [("bogus",), ("bogus", "--help"), ("--bogus",)])
def test_catalog_unknown_word_names_every_subcommand(monkeypatch, capsys, words):
    code, _, err = _run_cli(monkeypatch, capsys, "catalog", *words)

    assert code == 2
    assert err == (
        "llm-preflight catalog: error: choose init, refresh, prepare, probe or test\n"
        "run llm-preflight catalog --help for usage\n"
    )
