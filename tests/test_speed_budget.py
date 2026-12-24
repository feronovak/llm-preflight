import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "speed_budget", Path("scripts/speed_budget.py")
)
speed_budget = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(speed_budget)


def fake_clock(timings):
    """A probe runner that replays each probe's timings, in seconds."""
    left = {name: list(values) for name, values in timings.items()}
    return lambda probe: left[probe.name].pop(0)


def test_figures_are_the_median_over_bare_python_after_a_warm_up_run():
    probe = speed_budget.Probe("--version", ("--version",))
    run = fake_clock(
        {
            "bare Python": [9.0, 0.010, 0.012, 0.500],
            "--version": [9.0, 0.052, 0.900, 0.050],
        }
    )

    bare, over = speed_budget.measure([probe], runs=3, run=run)

    assert bare == pytest.approx(12.0)
    assert over == {"--version": pytest.approx(40.0)}


def mcp_taking(seconds):
    """A runner on which bare Python takes 10 ms, the MCP probe `seconds` and
    every other probe five seconds."""

    def run(probe):
        if probe is speed_budget.BARE:
            return 0.010
        return seconds if probe.name == "MCP start and tool list" else 5.010

    return run


def test_a_figure_over_its_limit_fails(capsys):
    assert speed_budget.main(["--runs", "1"], run=mcp_taking(0.071)) == 1

    out = capsys.readouterr()
    assert "bare Python: 10.0 ms" in out.out
    assert "MCP start and tool list: 61.0 ms over bare Python" in out.out
    assert "over its limit: MCP start and tool list" in out.err


def test_a_figure_at_its_limit_passes_and_other_figures_have_none(capsys):
    assert speed_budget.main(["--runs", "1"], run=mcp_taking(0.070)) == 0

    out = capsys.readouterr()
    for name in ("--version", "--help"):
        assert f"{name}: 5000.0 ms over bare Python" in out.out
    assert out.err == ""


def test_the_mcp_probe_asks_for_the_tool_list():
    assert '"method": "tools/list"' in speed_budget.MCP_SESSION


def test_every_probe_gets_its_expected_reply_from_the_checkout():
    for probe in (speed_budget.BARE, *speed_budget.PROBES):
        assert speed_budget.run_probe(probe) > 0


@pytest.mark.parametrize(
    "args",
    [("-c", "raise SystemExit(3)"), ("-c", "print('something else')")],
    ids=["non-zero exit", "wrong reply"],
)
def test_a_command_that_does_not_work_is_not_timed(args):
    probe = speed_budget.Probe("broken", args, expects="usage:")

    with pytest.raises(RuntimeError, match="broken"):
        speed_budget.run_probe(probe)


@pytest.mark.parametrize("runs", ["0", "-1", "many"])
def test_runs_must_be_a_positive_whole_number(runs, capsys):
    with pytest.raises(SystemExit) as exit_info:
        speed_budget.main(["--runs", runs])

    assert exit_info.value.code == 2
    assert "--runs" in capsys.readouterr().err


def test_the_coverage_target_ci_runs_checks_the_figures():
    workflow = Path(".github/workflows/tests.yml").read_text(encoding="utf-8")
    makefile = Path("Makefile").read_text(encoding="utf-8")
    recipe = makefile.split("\ncoverage:\n")[1].split("\n\n")[0]

    assert "- run: make coverage\n" in workflow
    assert "\tpython3 scripts/speed_budget.py" in recipe
