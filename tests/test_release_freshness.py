import importlib.util
import json
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

from llm_preflight import cli, pricing

ROOT = Path(__file__).parent.parent
SCRIPT = ROOT / "scripts/release_freshness.py"


def _script():
    spec = importlib.util.spec_from_file_location("release_freshness", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_release_freshness_passes_on_the_snapshot_review_day(
    capsys, snapshot_review_day
):
    today = snapshot_review_day.isoformat()

    assert _script().main(["--today", today]) == 0

    output = capsys.readouterr().out
    assert "FAIL" not in output
    assert f"Release freshness on {today}: pass" in output


def test_release_freshness_names_each_stale_example_and_its_reason(capsys):
    script = _script()
    assert script.main(["--today", "2027-01-23"]) == 1

    output = capsys.readouterr().out
    failed = [
        line.split()[2]
        for line in output.splitlines()
        if line.startswith("FAIL pricing-check")
    ]
    assert failed == [
        f"examples/{example}.json"
        for example in script.EXAMPLES
        if example not in script.EXPECTED_UNPRICED
    ]
    assert "mistral/mistral-large-4: official pricing snapshot is stale by 32 days" in (
        output
    )
    assert "Release freshness on 2027-01-23: fail" in output


def test_release_freshness_names_the_stale_override_example(capsys):
    assert _script().main(["--today", "2027-01-22"]) == 1

    output = capsys.readouterr().out
    assert "FAIL pricing-check examples/glm-5.3-openrouter-comparison.json" in output
    assert "OpenRouter Relace endpoint pricing pricing is stale by 31 days" in output
    assert "FAIL pricing-check examples/approved-smoke.json" in output


def test_release_freshness_accepts_only_expected_unpriced_examples(capsys, monkeypatch):
    script = _script()
    script.EXAMPLES = ("cohere-command-a-plus",)
    assert script.main(["--today", "2026-11-04"]) == 0
    assert "ok pricing-check examples/cohere-command-a-plus.json" in (
        capsys.readouterr().out
    )

    key = ("cohere", "command-a-plus-05-2026")
    monkeypatch.setitem(pricing.PUBLIC_PRICING, key, (1.0, 2.0, "2026-11-04"))
    monkeypatch.setitem(pricing.PUBLIC_PRICING_SOURCES, key, "https://example.test/")
    assert script.main(["--today", "2026-11-04"]) == 1
    output = capsys.readouterr().out
    assert "FAIL pricing-check examples/cohere-command-a-plus.json" in output
    assert "expected to be unpriced but has a bundled price" in output


def test_official_snapshots_stay_fresh_through_january_18(capsys):
    script = _script()
    assert script.main(["--today", "2027-01-18"]) == 0
    capsys.readouterr()

    assert script.main(["--today", "2027-01-19"]) == 1
    output = capsys.readouterr().out
    assert "official pricing snapshot is stale by 31 days" in output
    assert "official pricing snapshot is stale by 32 days" not in output
    assert "FAIL pricing-check examples/glm-5.3-flash.json" in output
    for example in ("kimi-k3.1-pro", "kimi-k3.1-pro-highspeed"):
        assert any(
            line.startswith("ok ") and example in line for line in output.splitlines()
        ), example


def test_restamped_official_snapshots_stay_fresh_through_january_18(capsys):
    script = _script()
    script.main(["--today", "2027-01-18"])
    output = capsys.readouterr().out
    assert "ok pricing-check examples/glm-5.3-flash.json" in output
    assert "ok pricing-check examples/bedrock-amazon-ergo-1.0.json" in output

    script.main(["--today", "2027-01-19"])
    output = capsys.readouterr().out
    assert "FAIL pricing-check examples/glm-5.3-flash.json" in output
    assert "zai/glm-5.3-flash: official pricing snapshot is stale by 31 days" in output


def test_release_freshness_checks_the_bedrock_ergo_example(capsys):
    script = _script()

    assert script.main(["--today", "2027-01-19"]) == 1
    assert (
        "FAIL pricing-check examples/bedrock-amazon-ergo-1.0.json"
        in capsys.readouterr().out
    )


def test_release_freshness_reports_stale_retirement_rows_in_the_examples(capsys):
    script = _script()
    script.EXAMPLES = ()

    assert script.main(["--today", "2027-01-21"]) == 0
    capsys.readouterr()
    assert script.main(["--today", "2027-01-22"]) == 1

    output = capsys.readouterr().out
    assert "FAIL audit-source examples: inconclusive" in output
    assert "stale" in output.split("FAIL audit-source examples")[1]


def test_release_freshness_script_exits_non_zero_on_a_stale_day():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--today", "2027-01-22"],
        cwd=ROOT.parent,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1, result.stderr
    assert "FAIL pricing-check examples/mistral-large-4.json" in result.stdout


def test_make_release_freshness_and_the_release_workflow_run_the_script():
    makefile = (ROOT / "Makefile").read_text()
    workflow = (ROOT / ".github/workflows/release.yml").read_text()
    recipe = makefile.split("release-freshness:\n", 1)[1].split("\n\n", 1)[0]

    assert recipe.strip() == "python3 scripts/release_freshness.py"
    assert workflow.index("make release-freshness") < workflow.index("python -m build")
    for example in _script().EXAMPLES:
        assert (ROOT / "examples" / f"{example}.json").is_file()


def test_release_freshness_without_today_uses_the_real_utc_date(monkeypatch, capsys):
    script = _script()
    monkeypatch.setattr(script, "today_utc", lambda: date(2027, 1, 22))

    assert script.main([]) == 1
    assert "Release freshness on 2027-01-22: fail" in capsys.readouterr().out


def _cli_json(monkeypatch, capsys, arguments):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *arguments])
    try:
        cli.main()
    except SystemExit as exc:
        status = exc.code
    else:
        status = 0
    return status, json.loads(capsys.readouterr().out)


def _pin_cli_day(monkeypatch, today):
    class PinnedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(today.year, today.month, today.day, tzinfo=tz)

    monkeypatch.setattr(pricing, "datetime", PinnedDatetime)
    monkeypatch.setattr("llm_preflight.retirements.today_utc", lambda: today)


@pytest.mark.parametrize(
    "today",
    [
        date.fromisoformat(value)
        for value in (
            "2026-10-13",
            "2026-10-14",
            "2026-10-26",
            "2026-10-28",
            "2026-10-29",
            "2026-10-30",
            "2026-10-31",
            "2026-11-12",
            "2026-11-13",
            "2026-11-14",
            "2026-11-04",
            "2026-11-26",
            "2026-12-01",
            "2026-12-04",
            "2026-12-05",
            "2026-12-21",
            "2026-12-22",
            "2027-01-01",
            "2026-12-29",
            "2027-01-02",
            "2027-01-06",
            "2027-01-07",
            "2027-01-11",
            "2027-01-12",
            "2027-01-21",
            "2027-01-22",
            "2027-01-23",
        )
    ],
)
def test_release_freshness_agrees_with_cli_at_snapshot_boundaries(
    monkeypatch, capsys, today
):
    script = _script()
    _pin_cli_day(monkeypatch, today)
    for example in script.EXAMPLES:
        path = ROOT / "examples" / f"{example}.json"
        status, report = _cli_json(
            monkeypatch,
            capsys,
            [str(path), "--pricing-check", "--require-fresh-data", "--no-env-file"],
        )
        reasons = script.pricing_reasons(path, today)
        assert bool(reasons) == (status != 0), (today, example, reasons, report)
        if reasons:
            assert reasons == [
                f"{row['provider']}/{row['model']}: {row['message']}"
                for row in report["warnings"]
            ]

    status, report = _cli_json(
        monkeypatch,
        capsys,
        [
            "--audit-source",
            str(ROOT / "examples"),
            "--ci",
            "--require-fresh-data",
            "--json",
        ],
    )
    decision, reasons = script.retirement_reasons(ROOT / "examples", today)
    assert decision == report["decision"]
    assert status == {"pass": 0, "none": 0, "fail": 1, "inconclusive": 3}[decision]
    assert reasons == [
        f"{row['path']}:{row['line']}: {row['model']} — "
        f"{row['retirement']['status']}: {row['retirement']['reason']}"
        for row in report["references"]
        if row["retirement"]["status"] in {"retired", "retiring", "stale"}
    ]


@pytest.mark.parametrize("strict", [False, True])
def test_release_freshness_matches_cli_for_optional_stale_override(
    monkeypatch, tmp_path, capsys, strict
):
    today = date(2026, 10, 14)
    _pin_cli_day(monkeypatch, today)
    path = tmp_path / "benchmark.json"
    path.write_text(
        json.dumps(
            {
                "prompt": "Reply with ok.",
                "require_current_pricing": strict,
                "models": [
                    {
                        "provider": "openai_compatible",
                        "model": "local",
                        "input_cost_per_million": 1,
                        "output_cost_per_million": 2,
                        "pricing_metadata": {
                            "as_of": "2026-01-01",
                            "source": "owner",
                        },
                    }
                ],
            }
        )
    )
    status, report = _cli_json(
        monkeypatch, capsys, [str(path), "--pricing-check", "--no-env-file"]
    )
    assert report["summary"]["stale"] == int(strict)
    assert report["models"][0]["as_of"] == "2026-01-01"
    assert status == int(strict)
    assert bool(_script().pricing_reasons(path, today)) == strict


@pytest.mark.parametrize(
    ("model", "expected_decision", "expected_status", "flagged"),
    [
        ("gpt-4-32k", "fail", 1, True),
        ("gpt-4o", "inconclusive", 3, True),
        ("claude-sonnet-5-5", "pass", 0, False),
        ("gpt-99-future", "none", 0, False),
    ],
)
def test_release_retirement_gate_matches_cli_for_each_decision(
    monkeypatch, tmp_path, capsys, model, expected_decision, expected_status, flagged
):
    today = date(2026, 10, 14)
    _pin_cli_day(monkeypatch, today)
    source = tmp_path / "app.py"
    source.write_text(f'model = "{model}"\n')
    status, report = _cli_json(
        monkeypatch, capsys, ["--audit-source", str(source), "--ci", "--json"]
    )
    decision, reasons = _script().retirement_reasons(source, today)
    assert decision == report["decision"] == expected_decision
    assert status == expected_status
    assert bool(reasons) == flagged


def test_latest_comparison_is_checked_for_release_price_freshness(capsys):
    assert _script().main(["--today", "2027-01-22"]) == 1
    assert (
        "FAIL pricing-check examples/current-model-comparison.json"
        in capsys.readouterr().out
    )
