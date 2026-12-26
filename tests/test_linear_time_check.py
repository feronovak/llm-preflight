"""The `assert_linear_time` check, on a clock that load slows for a while."""

import time

import pytest


def _machine(monkeypatch, cost, slow_runs):
    """A run of `cost(size)` CPU seconds, three times that in `slow_runs`."""
    clock = [0.0]
    runs = [0]

    def run(size):
        clock[0] += cost(size) * (3 if runs[0] in slow_runs else 1)
        runs[0] += 1

    monkeypatch.setattr(time, "process_time", lambda: clock[0])
    return run


# The runs a spell of load covers, wherever it starts.
SPELLS = [range(start, start + 3) for start in range(6)]


@pytest.mark.parametrize("slow_runs", SPELLS, ids=str)
def test_a_spell_of_load_does_not_fail_linear_work(
    monkeypatch, assert_linear_time, slow_runs
):
    run = _machine(monkeypatch, lambda size: size / 10_000, slow_runs)

    assert_linear_time(run, int, 4_000)


@pytest.mark.parametrize("slow_runs", [range(0), *SPELLS], ids=str)
def test_quadratic_work_fails_whatever_the_load(
    monkeypatch, assert_linear_time, slow_runs
):
    run = _machine(monkeypatch, lambda size: (size / 4_000) ** 2, slow_runs)

    with pytest.raises(AssertionError, match="grew to"):
        assert_linear_time(run, int, 4_000)
