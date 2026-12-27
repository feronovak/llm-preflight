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


SCAN = "source scan of the fixed files"
TEMPLATED = "scan of templated YAML"
EMPTY = "audit of an empty folder"
LIMITS = {
    "--version": 40,
    "--help": 40,
    "MCP start and tool list": 60,
    SCAN: 757,
    TEMPLATED: 1000,
}


def taking(slow=None, over=0):
    """A runner on which bare Python takes 10 ms and each probe adds its limit,
    the `slow` one `over` ms more."""

    def run(probe):
        if probe is speed_budget.BARE:
            return 0.010
        extra = over if probe.name == slow else 0
        return (10 + LIMITS[probe.name] + extra) / 1000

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


@pytest.fixture
def other_tree(tmp_path):
    """A folder that holds a second copy of the package, as far as the check sees."""
    (tmp_path / "llm_preflight").mkdir()
    (tmp_path / "llm_preflight" / "__init__.py").write_text("", encoding="utf-8")
    return tmp_path


def trees(other, here, there):
    """A runner where each tree takes `(empty, scan)` ms; bare Python takes 10."""

    def run(probe):
        if probe is speed_budget.BARE:
            return 0.010
        empty, scan = there if probe.cwd == other else here
        return (empty if probe.name == EMPTY else scan) / 1000

    return run


def same_count(probe):
    return "Coverage: 40 model references found"


@pytest.mark.parametrize(
    ("here", "there", "code"),
    [
        ((100, 301), (100, 300), 1),
        ((100, 300), (100, 300), 0),
        ((100, 250), (100, 300), 0),
        # Each tree's own empty audit is subtracted: 200 ms against 190.
        ((100, 300), (50, 240), 1),
        ((50, 240), (100, 300), 0),
    ],
    ids=["slower", "equal", "faster", "slower-scan", "slower-start"],
)
def test_the_scan_is_compared_with_the_other_tree(
    other_tree, here, there, code, capsys
):
    run = trees(other_tree, here, there)
    argv = ["--runs", "1", "--against", str(other_tree)]

    assert speed_budget.main(argv, run=run, count=same_count) == code

    out = capsys.readouterr()
    assert f"this checkout: {here[1] - here[0]}.0 ms" in out.out
    assert f"{other_tree}: {there[1] - there[0]}.0 ms" in out.out
    assert ("slower than" in out.err) == bool(code)


def test_trees_that_find_different_numbers_are_not_timed(other_tree, capsys):
    def count(probe):
        found = 39 if probe.cwd == other_tree else 40
        return f"Coverage: {found} model references found"

    def run(probe):
        raise AssertionError("a tree was timed")

    argv = ["--against", str(other_tree)]

    assert speed_budget.main(argv, run=run, count=count) == 1

    err = capsys.readouterr().err
    assert "39 model references" in err and "40 model references" in err


def test_a_folder_without_the_package_is_not_compared(tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        speed_budget.main(["--against", str(tmp_path)])

    assert exit_info.value.code == 2
    assert "no llm_preflight package" in capsys.readouterr().err


def test_the_templated_probe_reads_a_model_from_every_part(tmp_path):
    speed_budget.write_templated_files(tmp_path)
    probe = speed_budget.templated_probe(tmp_path)

    assert speed_budget.run_probe(probe) > 0
    assert speed_budget.found_count(probe) == (
        f"Coverage: {speed_budget.TEMPLATED_FOUND} model references found"
    )


def test_the_empty_folder_probe_works_in_the_checkout(tmp_path):
    assert speed_budget.run_probe(speed_budget.empty_probe(tmp_path)) > 0
