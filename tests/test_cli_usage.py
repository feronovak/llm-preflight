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


def test_mcp_help_prints_mcp_usage(monkeypatch, capsys):
    code, out, _ = _run_cli(monkeypatch, capsys, "mcp", "--help")

    assert code == 0
    assert "--workspace" in out
    assert "Local LLM Preflight MCP server" in out


def test_top_level_help_lists_subcommands(monkeypatch, capsys):
    _, out, _ = _run_cli(monkeypatch, capsys, "--help")

    for name in (
        "init",
        "migrate",
        "report",
        "attest",
        "verify",
        "gate",
        "draft-contract",
        "retirement-pr",
        "pricing-refresh",
        "mcp",
    ):
        assert f"\n  {name} " in out


def test_usage_error_is_one_line_plus_help_hint(monkeypatch, capsys):
    code, out, err = _run_cli(monkeypatch, capsys, "--quick", "hi")

    assert code == 2
    assert out == ""
    assert err.splitlines() == [
        "llm-preflight: error: --quick requires --models",
        "run llm-preflight --help for usage",
    ]


def test_standalone_parsers_hint_at_their_own_help(monkeypatch, capsys):
    name = "report"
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


@pytest.mark.parametrize(
    ("argv", "code"),
    [(["--quick", "hi"], 2), (["--help"], 0), (["--version"], 0)],
)
def test_module_run_names_the_module_command(monkeypatch, capsys, argv, code):
    monkeypatch.setattr(
        sys, "argv", ["/site-packages/llm_preflight/__main__.py", *argv]
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert exit_info.value.code == code
    assert "python3 -m llm_preflight" in text
    assert "__main__.py" not in text
