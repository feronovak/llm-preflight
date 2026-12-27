"""One command reads one date, so midnight UTC cannot split its answer."""

from __future__ import annotations

import json
import sys
from datetime import date

import pytest

from llm_preflight import cli, clock, mcp
from llm_preflight.plan import dry_run_plan

# By the second day the Gemini 3.8 Flash rates have changed and its rows are stale.
BEFORE, AFTER = date(2026, 12, 31), date(2027, 3, 1)
MODEL = {"provider": "gemini", "model": "gemini-3.8-flash"}
CONFIG = {
    "prompt": "ok",
    "models": [MODEL],
    "max_estimated_cost_usd": 1,
    "require_current_pricing": True,
}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    (tmp_path / "benchmark.json").write_text(json.dumps(CONFIG))
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text('MODEL = "gemini-3.8-flash"\n')
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_a_plan_prices_and_judges_on_one_date(monkeypatch):
    def read_again():
        raise AssertionError("the plan read the clock although it was given a date")

    monkeypatch.setattr(clock, "today_utc", lambda: AFTER)
    expected = dry_run_plan(dict(CONFIG), today=AFTER, pricing_evidence=True)
    monkeypatch.setattr(clock, "today_utc", lambda: BEFORE)
    earlier = dry_run_plan(dict(CONFIG), pricing_evidence=True)
    monkeypatch.setattr(clock, "today_utc", read_again)

    plan = dry_run_plan(dict(CONFIG), today=AFTER, pricing_evidence=True)

    for key in ("estimated_cost_usd", "maximum_estimated_cost_usd"):
        assert plan[key] == expected[key] != earlier[key]
    assert plan["retirements"] == expected["retirements"]


def _midnight_after(monkeypatch, reads):
    """A clock that shows BEFORE for `reads` reads and AFTER from then on."""
    seen = []

    def today():
        seen.append(None)
        return BEFORE if len(seen) <= reads else AFTER

    monkeypatch.setattr(clock, "today_utc", today)
    return seen


def _assert_one_date(monkeypatch, answer):
    """Wherever midnight falls, the answer is that of one of the two days."""
    total = _midnight_after(monkeypatch, sys.maxsize)
    before = answer()
    reads = len(total)
    _midnight_after(monkeypatch, 0)
    after = answer()
    assert before != after, "the answer does not depend on the date"
    for index in range(1, reads):
        _midnight_after(monkeypatch, index)
        assert answer() in (before, after), f"two dates after read {index}"


@pytest.mark.parametrize(
    "argv",
    [
        ["benchmark.json", "--dry-run"],
        ["benchmark.json", "--dry-run", "--json"],
        ["benchmark.json", "--doctor"],
        ["benchmark.json", "--pricing-check"],
        ["--audit-source", "source"],
        ["migrate", "benchmark.json", "--source", "source"],
        ["pricing-refresh", "benchmark.json", "--offline", "--json"],
    ],
)
def test_a_command_uses_one_date(workspace, monkeypatch, capsys, argv):
    def answer():
        monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
        try:
            cli.main()
            code = 0
        except SystemExit as exit_:
            code = exit_.code
        return code, capsys.readouterr()

    _assert_one_date(monkeypatch, answer)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("dry_run_plan", {"config": "benchmark.json"}),
        ("migrate_plan", {"config": "benchmark.json"}),
        ("audit_source", {"path": "source"}),
    ],
)
def test_an_mcp_call_uses_one_date(workspace, monkeypatch, tool, arguments):
    def answer():
        # Each call takes its own date: the server process outlives a day.
        return mcp._call(tool, arguments, workspace, {}, standard=True)

    _assert_one_date(monkeypatch, answer)
