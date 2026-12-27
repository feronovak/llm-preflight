"""One command reads one date, so midnight UTC cannot split its answer."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import date, timedelta
from itertools import count

import pytest

from llm_preflight import catalog, cli, clock, mcp, retirement_pr, runner
from llm_preflight import plan as planning
from llm_preflight.change_plan import git_change_plan
from llm_preflight.commands import migrate as migrate_command
from llm_preflight.plan import dry_run_plan

# By the second day the Gemini 3.8 Flash rates have changed and its rows are stale.
BEFORE, AFTER = date(2026, 12, 31), date(2027, 3, 1)
# Two days on which the bundled data is about to expire and says how soon.
NOTICE = date(2027, 1, 19), date(2027, 1, 20)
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


def _midnight_after(monkeypatch, reads, days=(BEFORE, AFTER)):
    """A clock that shows the first day for `reads` reads, then the second."""
    seen = []

    def today():
        seen.append(None)
        return days[0] if len(seen) <= reads else days[1]

    monkeypatch.setattr(clock, "today_utc", today)
    return seen


def _assert_one_date(monkeypatch, answer, days=(BEFORE, AFTER)):
    """Wherever midnight falls, the answer is that of one of the two days."""
    total = _midnight_after(monkeypatch, sys.maxsize, days)
    before = answer()
    reads = len(total)
    _midnight_after(monkeypatch, 0, days)
    after = answer()
    assert before != after, "the answer does not depend on the date"
    for index in range(1, reads):
        _midnight_after(monkeypatch, index, days)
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
    "argv",
    [
        ["benchmark.json", "--dry-run"],
        ["benchmark.json", "--doctor"],
        ["--audit-source", "source"],
    ],
)
def test_an_expiry_notice_counts_from_the_command_date(
    workspace, monkeypatch, capsys, argv
):
    def answer():
        monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
        try:
            cli.main()
            code = 0
        except SystemExit as exit_:
            code = exit_.code
        return code, capsys.readouterr()

    _assert_one_date(monkeypatch, answer, NOTICE)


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


def _a_new_day_each_read(monkeypatch):
    days = count()
    monkeypatch.setattr(clock, "today_utc", lambda: BEFORE + timedelta(days=next(days)))


class _Sent(Exception):
    """Stands for the first paid request: nothing is sent."""


@pytest.mark.parametrize("command", ["migrate", "retirement-pr"])
def test_the_smoke_is_budgeted_and_run_on_the_command_date(
    workspace, monkeypatch, command
):
    config = workspace / "benchmark.json"
    config.write_text('{"prompt":"ok","models":[{"provider":"mock","model":"m"}]}')
    dates = []

    def report(*args, **kwargs):
        dates.append(kwargs["today"] if "today" in kwargs else args[1])
        kwargs["smoke_for"](config)

    def paid_run(*args, today=None, **kwargs):
        dates.append(today)
        raise _Sent

    monkeypatch.setattr(migrate_command, "build_migrate_report", report)
    monkeypatch.setattr(retirement_pr, "run", report)
    monkeypatch.setattr(
        planning, "check_budget", lambda *_, today=None: dates.append(today)
    )
    monkeypatch.setattr(runner, "paid_run", paid_run)
    argv = {
        "migrate": [
            *("migrate", "benchmark.json", "--output", "new.json", "--run"),
            *("--verify-approval-receipt", "receipt.json"),
        ],
        "retirement-pr": ["retirement-pr", "--source", "source", "--body", "b.md"],
    }[command]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    _a_new_day_each_read(monkeypatch)

    with pytest.raises(_Sent):
        cli.main()

    assert dates == [dates[0]] * 3


def _listing(monkeypatch, provider, model):
    monkeypatch.setenv(f"{provider.upper()}_API_KEY", "test")
    monkeypatch.setitem(
        catalog.DISCOVERERS,
        provider,
        lambda source: [{"provider": provider, "model": model}],
    )


def test_a_discovered_model_is_priced_on_the_given_date(monkeypatch):
    # Its cache-write rate starts on 2027-01-12.
    _listing(monkeypatch, "gemini", "gemini-4-argon")
    config = {"discovery": [{"provider": "gemini", "limit": 1}]}
    day, next_day = date(2027, 1, 11), date(2027, 1, 12)
    monkeypatch.setattr(clock, "today_utc", lambda: day)
    expected = catalog.resolve_models(config)
    monkeypatch.setattr(clock, "today_utc", lambda: next_day)

    assert catalog.resolve_models(config, today=day) == expected


def test_init_takes_one_date(tmp_path, monkeypatch):
    argv = ["init", str(tmp_path / "benchmark.json"), "--template", "provider"]
    argv += ["--provider", "gemini", "--model", "gemini-3.8-flash"]
    argv += ["--api-key-env", "GEMINI_API_KEY"]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    reads = _midnight_after(monkeypatch, sys.maxsize)

    cli.main()

    assert len(reads) == 1


def test_a_change_plan_judges_every_file_on_one_date(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        [
            *("git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t"),
            *("commit", "-q", "--allow-empty", "-m", "start"),
        ],
        check=True,
    )
    for name in ("one.py", "two.py"):
        (tmp_path / name).write_text('MODEL = "gemini-3.8-flash"\n')
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    reads = _midnight_after(monkeypatch, sys.maxsize)

    git_change_plan(tmp_path)

    assert len(reads) == 1


def test_a_pricing_refresh_reads_and_prices_on_one_date(workspace, monkeypatch, capsys):
    _listing(monkeypatch, "openrouter", "google/gemini-3.8-flash")
    (workspace / "benchmark.json").write_text(
        '{"prompt":"ok","models":[{"provider":"openrouter",'
        '"model":"google/gemini-3.8-flash"}]}'
    )
    dates = []
    real = catalog.discover_models

    def discover(source, today=None):
        dates.append(today)
        return real(source, today)

    monkeypatch.setattr(catalog, "discover_models", discover)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "pricing-refresh", "benchmark.json", "--json"]
    )
    _a_new_day_each_read(monkeypatch)

    cli.main()

    assert dates and dates[0] is not None
