"""Pin whole audit, dry-run and compare outputs, so a refactor cannot move them."""

import json
import shutil
import sys
from datetime import date

import pytest
from test_source_audit import TABLE, TODAY

from llm_preflight import cli, clock, retirements
from llm_preflight.compare import compare_results, replay_config
from llm_preflight.reporting import format_audit_source, format_dry_run_plan
from llm_preflight.scan.audit import audit_source


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", TABLE)
    monkeypatch.setattr(shutil, "which", lambda name: None)


def _lines(*lines):
    return "".join(f"{line}\n" for line in lines)


DECISION = (
    "Decision: fail — 1 file audited; 6 model references: 4 retired, "
    "1 retiring or stale, 1 unknown. "
    "Oldest bundled row reviewed 2026-10-01, 8 days ago."
)
NOT_AUDITED = (
    "Not audited: 1 file or folder that could not be opened or read as UTF-8 "
    "text, or over the size limit."
)
FILES = (
    "Files: every file under the path; .gitignore is not applied because "
    "git is not installed."
)
COVERAGE = "Coverage: 6 model references found, 1 unknown, 1 runtime-built, 0 skipped."
REPLACED = "  gpt-gone (4 references) — retired 2026-10-01, replacement gpt-new"
NEXT_GONE = (
    '    Next: llm-preflight --quick "<your prompt>" '
    "--models openai:gpt-gone,openai:gpt-new --dry-run"
)
GOING = (
    "Retiring or stale:",
    "  gpt-going (1 reference) — retiring 2027-04-01, no single replacement recorded",
    "    app.py:5",
    (
        "    Next: no single replacement recorded; read the page, choose one and "
        "preflight it (https://example.test/deprecations)"
    ),
)


def _audit(root):
    (root / "app.py").write_text(
        'a = "gpt-gone"\nb = "gpt-gone"\nc = "gpt-gone"\nd = "gpt-gone"\n'
        'e = "gpt-going"\nmodel = f"gpt-{x}"\nf = "gpt-5.4-mini"\n'
    )
    (root / "other.py").write_text('m = "gpt-4o"\n', encoding="utf-16")
    return audit_source(root, today=TODAY)


def test_audit_text_in_full(tmp_path, table):
    assert format_audit_source(_audit(tmp_path), today=TODAY) == _lines(
        DECISION,
        "Exit 0 — add --ci to exit 1 on this decision.",
        FILES,
        NOT_AUDITED,
        COVERAGE,
        "Retired:",
        REPLACED,
        "    app.py:1",
        "    app.py:2",
        "    app.py:3",
        "    1 more location — use --all",
        NEXT_GONE,
        *GOING,
        "Unknown (no data): 1 reference — use --all to list them.",
    )


def test_audit_text_in_full_with_every_flag(tmp_path, table, monkeypatch, capsys):
    monkeypatch.setattr(clock, "today_utc", lambda: TODAY)
    _audit(tmp_path)
    argv = ["llm-preflight", "--audit-source", str(tmp_path), "--all", "--ci"]
    argv += ["--require-fresh-data", "--fail-on-call-sites"]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as exit_:
        cli.main()

    text = capsys.readouterr().out
    assert exit_.value.code == 1
    assert text == _lines(
        DECISION,
        (
            "Exit 1 (--ci): a referenced model is retired; 1 reference has no "
            "snapshot row and is not verified; 1 runtime-built reference is not "
            "verified."
        ),
        FILES,
        NOT_AUDITED,
        COVERAGE,
        "Retired:",
        REPLACED,
        "    app.py:1",
        "    app.py:2",
        "    app.py:3",
        "    app.py:4",
        NEXT_GONE,
        *GOING,
        "Unknown (no data): 1 reference:",
        "  gpt-5.4-mini (1 reference) — unknown",
        "    app.py:7",
        "Runtime-built:",
        "    app.py:6",
    )


def test_audit_json_under_ci_keeps_stderr_empty_for_a_breaking_call(
    tmp_path, monkeypatch, capsys
):
    """With an unreadable file beside it: the exit code and the JSON say both."""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(clock, "today_utc", lambda: date(2026, 12, 26))
    (tmp_path / "app.py").write_text(
        "import anthropic\nclient = anthropic.Anthropic()\n"
        "r = client.messages.create(model='claude-opus-4-6', max_tokens=4000, "
        "temperature=0, messages=[{'role': 'user', 'content': 'hi'}])\n"
    )
    (tmp_path / "other.py").write_text('m = "gpt-4o"\n', encoding="utf-16")
    argv = ["llm-preflight", "--audit-source", str(tmp_path), "--ci", "--json"]
    argv += ["--to", "claude-sonnet-5-6", "--fail-on-call-sites"]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as exit_:
        cli.main()

    captured = capsys.readouterr()
    assert exit_.value.code == 1
    assert captured.err == ""
    assert json.loads(captured.out)["files_unreadable"] == 1


BREAKS = (
    "import anthropic\nclient = anthropic.Anthropic()\n"
    "r = client.messages.create(model='claude-opus-4-6', max_tokens=4000, "
    "temperature=0, messages=[{'role': 'user', 'content': 'hi'}])\n"
)


@pytest.mark.parametrize(
    ("source", "flags", "code", "warning"),
    [
        (
            'm = "claude-sonnet-5-6"\n',
            [],
            0,
            (
                "a stale snapshot row on an active model is a warning; "
                "add --require-fresh-data to exit 3"
            ),
        ),
        (
            BREAKS,
            ["--to", "claude-sonnet-5-6", "--fail-on-call-sites"],
            1,
            "a stale snapshot row on an active model is a warning",
        ),
    ],
    ids=["warning", "outranked"],
)
def test_audit_json_under_ci_warns_about_a_stale_row_on_stderr(
    tmp_path, monkeypatch, capsys, source, flags, code, warning
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(clock, "today_utc", lambda: date(2027, 3, 1))
    (tmp_path / "app.py").write_text(source)
    argv = ["llm-preflight", "--audit-source", str(tmp_path), "--ci", "--json"]
    monkeypatch.setattr(sys, "argv", [*argv, *flags])

    try:
        cli.main()
        exited = 0
    except SystemExit as exc:
        exited = exc.code

    assert (exited, capsys.readouterr().err) == (code, f"Warning: {warning}.\n")


MODELS = [{"provider": "openai", "model": "gpt-gone"}] + [
    {"provider": "openai", "model": f"m{i}"} for i in range(10)
]
PLAN = {
    "benchmark": None,
    "models": MODELS,
    "tests": ["a", "b"],
    "requests": 11,
    "possible_requests": 22,
    "retry_max_attempts": 2,
    "estimated_cost_usd": 0.5,
    "maximum_estimated_cost_usd": 1,
    "budget_limits": {
        "max_requests": 5,
        "max_estimated_cost_usd": 2,
        "violations": ["too many requests"],
    },
    "stop_on": "failure",
    "save_responses": "all",
    "pricing_warnings": [
        {"provider": "openai", "model": f"m{i}", "message": f"review {i}"}
        for i in range(11)
    ],
    "configuration_warnings": [
        {"provider": "openai", "model": "m1", "message": "check it"}
    ],
}


def test_dry_run_plan_in_full(table):
    assert format_dry_run_plan(PLAN, TODAY) == _lines(
        "=== RUN PLAN === Oldest bundled row reviewed 2026-10-01, 8 days ago.",
        "Benchmark: llm-benchmark",
        "Models: 11 selected (openai: 11)",
        "Tests: a, b",
        "Requests: 11 nominal; up to 22 with 2 attempts",
        "Cost: $0.500000 nominal; up to $1.000000",
        "Limits: max_requests 5; max_estimated_cost_usd $2.000000",
        "Limit breach: too many requests",
        "Stop on: failure",
        "Saved responses: all",
        "Pricing warnings: 11 models need pricing review.",
        *(f"- m{i}: review {i}" for i in range(10)),
        "- ... and 1 more (use --json for all)",
        "Configuration warnings:",
        "- openai/m1: check it",
    )


def test_dry_run_plan_with_coverage_lists_only_ignored_owner_prices(table):
    plan = {
        **PLAN,
        "models": MODELS[:2],
        "estimated_cost_usd": None,
        "maximum_estimated_cost_usd": None,
        "budget_limits": None,
        "stop_on": "none",
        "configuration_warnings": [],
        "pricing_coverage": {"summary": {}},
        "pricing_warnings": [
            {
                "provider": "openai",
                "model": "m0",
                "code": "owner_price_ignored",
                "message": "ignored",
            },
            {"provider": "openai", "model": "m1", "message": "other"},
        ],
    }

    assert format_dry_run_plan(plan, TODAY) == _lines(
        "=== RUN PLAN === Oldest bundled row reviewed 2026-10-01, 8 days ago.",
        "Benchmark: llm-benchmark",
        "Models: openai:gpt-gone, openai:m0",
        "Tests: a, b",
        "Requests: 11 nominal; up to 22 with 2 attempts",
        "Cost: unavailable",
        "Stop on: never",
        "Saved responses: all",
        "Pricing warnings:",
        "- openai/m0: ignored",
    )


def _row(name, latency, success, valid, cost):
    summary = {
        "latency_seconds": {"p95": latency},
        "success_rate": success,
        "valid_output_rate": valid,
        "estimated_cost_usd": cost,
    }
    return {"name": name, "summary": summary}


def test_compare_results_in_full():
    baseline = {"models": [_row("a", 0, 1, 1, 0), _row("gone", 1, 1, 1, 1)]}
    current = {
        "models": [_row("new", 1, 1, 1, 1), _row("a", 2, 0.5, None, 1)],
        "decision": {"state": "fail"},
        "cancelled": True,
    }

    assert compare_results(baseline, current) == {
        "ok": False,
        "cost_comparability": "unknown",
        "comparability": "unknown",
        "warnings": [
            "one or both results lack provenance; compare metric deltas with care",
            "the current result's own decision is fail",
            "a stopped run is incomplete and cannot pass a comparison",
        ],
        "models": [
            {"name": "gone", "status": "removed", "regressions": ["removed"]},
            {"name": "new", "status": "added", "regressions": []},
            {
                "name": "a",
                "status": "compared",
                "latency_p95_delta_seconds": 2,
                "cost_delta_usd": 1,
                "success_rate_delta": -0.5,
                "valid_output_rate_delta": None,
                "regressions": [
                    "latency_p95",
                    "success_rate",
                    "valid_output_rate",
                    "cost",
                ],
            },
        ],
    }


def test_replay_config_in_full():
    entry = {"provider": "openai", "model": "gpt-x"}
    result = {
        "source_config": {"models": [entry], "discovery": [{"provider": "openai"}]},
        "models": [{**entry, "name": "one"}, {**entry, "name": "two"}],
        "pricing_ledger": [
            {**entry, "input_cost_per_million": 1},
            {**entry, "input_cost_per_million": 2},
            "not a row",
        ],
        "settings": {
            "repetitions": 3,
            "concurrency": 2,
            "request": {"max_output_tokens": 5, "temperature": 0},
            "preset_output_limit": True,
        },
    }

    config = replay_config(result)

    assert json.dumps(config) == json.dumps(
        {
            "models": [
                {**entry, "name": "one", "input_cost_per_million": 1},
                {**entry, "name": "two", "input_cost_per_million": 2},
            ],
            "discovery": [],
            "repetitions": 3,
            "concurrency": 2,
            "request": {"temperature": 0},
        }
    )
