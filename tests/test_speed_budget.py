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


LIMITS = {"--version": 40, "--help": 40, "MCP start and tool list": 60}


def taking(slow=None, over=0):
    """A runner on which bare Python takes 10 ms and each probe adds its limit,
    the `slow` one `over` ms more."""

    def run(probe):
        if probe is speed_budget.BARE:
            return 0.010
        extra = over if probe.name == slow else 0
        return (10 + LIMITS.get(probe.name, 500) + extra) / 1000

    return run


@pytest.mark.parametrize("name", LIMITS)
def test_a_figure_over_its_limit_fails(name, capsys):
    assert speed_budget.main(["--runs", "1"], run=taking(name, over=1)) == 1

    out = capsys.readouterr()
    assert "bare Python: 10.0 ms" in out.out
    assert f"{name}: {LIMITS[name] + 1}.0 ms over bare Python" in out.out
    assert f"over its limit: {name} may add {LIMITS[name]} ms" in out.err


def test_figures_at_their_limits_pass(capsys):
    assert speed_budget.main(["--runs", "1"], run=taking()) == 0

    assert capsys.readouterr().err == ""


def test_the_scan_figure_is_printed_and_has_no_limit(capsys):
    assert speed_budget.main(["--runs", "1"], run=taking()) == 0

    out = capsys.readouterr().out
    assert "source scan of the fixed files: 500.0 ms over bare Python" in out


def test_the_scan_probe_audits_every_fixed_file(tmp_path):
    speed_budget.write_scan_files(tmp_path)

    assert speed_budget.run_probe(speed_budget.scan_probe(tmp_path)) > 0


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
