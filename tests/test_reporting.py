import json
import subprocess
import sys
from pathlib import Path

import pytest

from llm_preflight.reporting import (
    _AUDIT_SECTIONS,
    _audit_verdicts,
    format_verify,
    render_job_summary,
    render_report_html,
)
from llm_preflight.retirements import FINDING_STATUSES


@pytest.mark.parametrize(
    ("fixture", "state"),
    [
        ("schema-baseline", "pass"),
        ("schema-break", "fail"),
        ("cheaper-candidate-fails", "fail"),
        ("latency-cost-change", "pass"),
    ],
)
def test_synthetic_gallery_declares_coverage_for_its_intended_decision(fixture, state):
    result = json.loads((Path("examples/reports") / f"{fixture}.json").read_text())
    summary = render_job_summary(result)
    assert f"**Decision:** {state}" in summary
    assert "Legacy artifact" not in summary
    assert "Estimated cost: n/a" not in summary


def sample_result():
    return {
        "schema_version": 1,
        "run_id": "private-run-identifier",
        "timestamp": "2026-09-24T10:00:00+00:00",
        "benchmark": "private-project-name",
        "environment": {"hostname": "alice-workstation", "python": "3.13.1"},
        "source_config_path": "/home/alice/private/config.json",
        "prompt_name": "customer-support-prompt",
        "prompt_sha256": "a" * 64,
        "source_config": {"prompt": "private prompt contents"},
        "total_estimated_cost_usd": 0.002,
        "cost_confidence": "complete",
        "cost_coverage": {
            "known_requests": 4,
            "missing_usage_requests": 0,
            "missing_price_requests": 0,
            "unobserved_retry_requests": 0,
        },
        "usage_coverage": {"input_tokens": 4, "output_tokens": 4},
        "total_input_tokens": 100,
        "total_output_tokens": 20,
        "models": [
            {
                "name": "internal-deployment-name",
                "provider": "mock",
                "model": '<img src=x onerror="alert(1)">',
                "summary": {
                    "requests": 4,
                    "successful": 3,
                    "failed": 1,
                    "success_rate": 0.75,
                    "valid_output_rate": 0.5,
                    "contract_only_failures": 0,
                    "latency_seconds": {"p50": 0.3, "p95": 0.8},
                    "estimated_cost_usd": 0.002,
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "failure_reasons": {"private response text": 1},
                },
                "samples": [{"prompt": "private prompt", "response": "private reply"}],
            }
        ],
        "pricing_coverage": {
            "models": [
                {
                    "provider": "mock",
                    "model": '<img src=x onerror="alert(1)">',
                    "status": "<script>alert(1)</script>",
                    "source": "official snapshot",
                    "as_of": "2026-09-24",
                    "source_url": "https://example.test/private?token=do-not-export",
                }
            ]
        },
        "baseline_diff": {
            "ok": False,
            "comparability": "compatible",
            "warnings": ["private baseline path"],
            "models": [{"regressions": ["cost", "latency_p95"]}],
        },
        "decision": {"state": "pass", "reason": "untrusted decision text"},
    }


_UNPROVEN = "the current result's own decision is inconclusive"
_STOPPED = "a stopped run is incomplete and cannot pass a comparison"
_NOTHING = "nothing was compared: no model is in both results"


@pytest.mark.parametrize(
    ("warnings", "regressions", "expected"),
    [
        ([_UNPROVEN], [], "inconclusive"),
        ([_UNPROVEN], ["cost"], "regression"),
        ([_UNPROVEN, _STOPPED], [], "regression"),
        ([_UNPROVEN, _NOTHING], [], "regression"),
        ([], [], "regression"),
    ],
    ids=["only-inconclusive", "regression", "stopped", "nothing-compared", "older"],
)
def test_report_does_not_call_an_inconclusive_comparison_a_regression(
    warnings, regressions, expected
):
    result = sample_result()
    result["cancelled"] = True
    result["baseline_diff"]["warnings"] = warnings
    result["baseline_diff"]["models"] = [{"regressions": regressions}]

    assert f"Baseline comparison: {expected}" in render_report_html(result)


def test_html_report_summarizes_v1_result_without_private_metadata_or_active_markup():
    html = render_report_html(sample_result())

    assert "Decision: fail" in html
    assert "Comparability: compatible" in html
    assert "Baseline comparison: regression" in html
    assert "Contract validity" in html
    assert "Requests: 4" in html
    assert "contract-only failures: 0" in html
    assert "100" in html and "20" in html
    assert "0.002" in html
    assert "official provider snapshot" in html
    assert "private-project-name" not in html
    assert "private-run-identifier" not in html
    assert "alice-workstation" not in html
    assert "untrusted decision text" not in html
    assert "private baseline path" not in html
    assert "internal-deployment-name" not in html
    assert "/home/alice" not in html
    assert "private prompt" not in html
    assert "private reply" not in html
    assert "private response text" not in html
    assert "do-not-export" not in html
    assert "<img src=x" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "https://" not in html
    assert "<script" not in html


def test_job_summary_is_compact_and_omits_prompts_and_local_paths():
    summary = render_job_summary(sample_result())

    assert "## LLM Preflight" in summary
    assert "**Decision:** fail" in summary
    assert "Contract-only failures: 0" in summary
    assert "**Comparability:** compatible" in summary
    assert "**Baseline comparison:** regression" in summary
    assert "cost" in summary
    assert "private-project-name" not in summary
    assert "private-run-identifier" not in summary
    assert "alice-workstation" not in summary
    assert "/home/alice" not in summary
    assert "private prompt" not in summary
    assert "private reply" not in summary
    assert "private response text" not in summary


def test_legacy_complete_zero_cost_is_not_verified_evidence():
    result = sample_result()
    result.pop("cost_coverage")
    result["models"][0]["summary"].update(
        requests=1,
        failed=0,
        successful=1,
        success_rate=1,
        valid_output_rate=1,
        estimated_cost_usd=0,
        input_tokens=0,
        output_tokens=0,
    )
    result["models"][0]["samples"] = [
        {"ok": True, "valid_output": True, "input_tokens": None, "output_tokens": None}
    ]
    result["cost_confidence"] = "complete"
    result["pricing_coverage"] = {"summary": {"billable": 1}, "models": []}
    html = render_report_html(result)
    summary = render_job_summary(result)
    assert "Decision: inconclusive" in html
    assert "estimated cost: n/a" in html
    assert "Legacy artifact: cost completeness is unverified" in html
    assert "Estimated cost: n/a" in summary
    assert "Legacy artifact: cost completeness is unverified" in summary
    assert (
        result["cost_confidence"] == "complete"
    )  # Rendering does not rewrite history.


def test_saved_result_renderer_rejects_unknown_major_schema():
    payload = sample_result()
    payload["schema_version"] = 2

    with pytest.raises(ValueError, match="schema version 1"):
        render_report_html(payload)


def test_contract_only_failure_count_is_unavailable_when_older_summary_omits_it():
    payload = sample_result()
    del payload["models"][0]["summary"]["contract_only_failures"]

    assert "contract-only failures: n/a" in render_report_html(payload)


def test_saved_result_renderer_rejects_malformed_result_shape():
    with pytest.raises(ValueError, match="models"):
        render_job_summary({"schema_version": 1, "models": "not-a-list"})

    payload = sample_result()
    payload["models"][0]["samples"] = "not-a-list"
    with pytest.raises(ValueError, match="samples"):
        render_report_html(payload)

    payload = sample_result()
    payload["models"][0]["summary"]["valid_output_rate"] = "unknown"
    with pytest.raises(ValueError, match="valid_output_rate"):
        render_report_html(payload)

    with pytest.raises(ValueError, match="non-empty"):
        render_report_html({"schema_version": 1, "models": []})


@pytest.mark.parametrize("profiled", [False, True])
def test_null_rate_is_refused(tmp_path, profiled):
    payload = sample_result()
    model = payload["models"][0]
    model["summary"]["valid_output_rate"] = None
    if profiled:
        model["profiles"] = [{"name": "p", "summary": model.pop("summary")}]
    saved = tmp_path / "result.json"
    saved.write_text(json.dumps(payload))

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "llm_preflight",
            "report",
            str(saved),
            "--format",
            "markdown",
        ],
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 2
    assert "saved result valid_output_rate must be between 0 and 1" in completed.stderr


def test_report_command_writes_an_offline_html_file_without_provider_calls(
    monkeypatch, tmp_path
):
    import sys

    from llm_preflight import cli

    source = tmp_path / "result.json"
    source.write_text(json.dumps(sample_result()))
    destination = tmp_path / "report.html"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "report",
            str(source),
            "--format",
            "html",
            "--output",
            str(destination),
        ],
    )

    cli.main()

    assert destination.read_text().startswith("<!doctype html>")


def test_synthetic_gallery_fixtures_render_without_live_provider_calls():
    gallery = Path(__file__).parents[1] / "examples" / "reports"

    reports = [
        render_report_html(json.loads(path.read_text()))
        for path in gallery.glob("*.json")
    ]

    assert len(reports) == 4
    assert all("Limitations:" in report for report in reports)
    assert any("Decision: fail" in report for report in reports)
    assert any("Baseline comparison: regression" in report for report in reports)


FORBIDDEN_WORDS = (
    "certified",
    "certificate",
    "guaranteed",
    "compliant",
    "nutrition label",
)


def _card_model(provider, model, *, valid, p95, cost, requests=16):
    return {
        "name": f"private-{model}",
        "provider": provider,
        "model": model,
        "summary": {
            "requests": requests,
            "successful": requests,
            "failed": 0,
            "success_rate": 1.0,
            "valid_output_rate": valid / requests,
            "contract_only_failures": 0,
            "latency_seconds": {"p50": p95 / 2, "p95": p95},
            "estimated_cost_usd": cost,
            "input_tokens": 100 * requests,
            "output_tokens": 20 * requests,
        },
        "samples": [{"ok": True, "valid_output": i < valid} for i in range(requests)],
    }


def test_rows_name_entries_sharing_a_model():
    result = sample_result()
    template = result["models"][0]
    result["models"] = [
        {**template, "name": "route-a", "provider": "mock", "model": "same-id"},
        {**template, "name": "route-b", "provider": "mock", "model": "same-id"},
        {**template, "name": "solo", "provider": "mock", "model": "other"},
    ]

    html = render_report_html(result)

    assert "mock/same-id (route-a)" in html
    assert "mock/same-id (route-b)" in html
    assert "mock/other" in html
    assert "mock/other (solo)" not in html


def test_pricing_rows_name_entries_sharing_a_model():
    result = sample_result()
    result["pricing_coverage"] = {
        "models": [
            {
                "provider": "mock",
                "model": "same-id",
                "name": name,
                "status": "priced",
                "source": "user override",
                "as_of": as_of,
            }
            for name, as_of in (("route-a", "2026-12-01"), ("route-b", None))
        ]
    }

    html = render_report_html(result)

    assert "mock/same-id (route-a)" in html
    assert "mock/same-id (route-b)" in html


@pytest.mark.parametrize("dangling", [False, True])
def test_report_output_refuses_a_symbolic_link(monkeypatch, tmp_path, capsys, dangling):
    import sys

    from llm_preflight import cli

    source = tmp_path / "result.json"
    source.write_text(json.dumps(sample_result()))
    target = tmp_path / "victim.txt"
    if not dangling:
        target.write_text("keep\n")
    link = tmp_path / "link.html"
    link.symlink_to(target)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "report",
            str(source),
            "--format",
            "html",
            "--output",
            str(link),
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "symbolic link" in err
    assert str(link) in err
    assert (target.read_text() == "keep\n") if not dangling else not target.exists()


@pytest.mark.parametrize("alias", ["same", "hardlink", "linked_input"])
def test_report_refuses_to_write_over_a_file_it_reads(
    monkeypatch, tmp_path, capsys, alias
):
    import sys

    from llm_preflight import cli

    source = tmp_path / "result.json"
    source.write_text(json.dumps(sample_result()))
    given, output, kept = source, source, source
    extra = ["--format", "html"]
    if alias == "hardlink":
        output = tmp_path / "other.json"
        output.hardlink_to(source)
    elif alias == "linked_input":
        given = tmp_path / "latest.json"
        given.symlink_to(source)
    before = kept.read_text()
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "report", str(given), *extra, "--output", str(output)],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert "refusing to overwrite" in capsys.readouterr().err
    assert kept.read_text() == before


def _modules_loaded_by(module):
    """The modules a fresh interpreter holds after importing `module`."""
    script = f"import sys, {module}; print('\\n'.join(sys.modules))"
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=True,
    )
    return set(completed.stdout.split())


def test_reporting_loads_no_network_module():
    loaded = _modules_loaded_by("llm_preflight.reporting")

    assert not loaded & {"http.client", "socket", "ssl", "urllib.request"}


def test_mcp_does_not_import_cli():
    assert "llm_preflight.cli" not in _modules_loaded_by("llm_preflight.mcp")


def test_verdicts_are_not_copied_without_a_data_file():
    verdict = {"status": "retired"}
    audit = {"references": [{"model": "gpt-4o", "retirement": verdict}]}

    assert _audit_verdicts(audit)[0] is verdict


def test_report_html_on_an_ascii_stdout_uses_character_references(tmp_path):
    payload = sample_result()
    payload["pricing_coverage"] = {
        "models": [
            {
                "provider": "mock",
                "model": "m",
                "status": "priced",
                "source": "user override",
                "as_of": "• é 😀",
            }
        ]
    }
    saved = tmp_path / "result.json"
    saved.write_text(json.dumps(payload))

    completed = subprocess.run(
        [sys.executable, "-m", "llm_preflight", "report", str(saved)],
        capture_output=True,
        env={"PYTHONIOENCODING": "ascii"},
        check=False,
    )

    assert completed.returncode == 0
    assert completed.stdout.isascii()
    assert b"&#8226; &#233; &#128512;" in completed.stdout


def test_audit_sections_list_every_finding_status_once():
    listed = [status for statuses in _AUDIT_SECTIONS.values() for status in statuses]
    assert sorted(listed) == sorted(FINDING_STATUSES)


@pytest.mark.parametrize(
    ("age", "text"), [(0, "0 days ago"), (1, "1 day ago"), (2, "2 days ago")]
)
def test_verify_counts_the_days_since_the_check(age, text):
    report = {
        "record": "run.preflight.json",
        "result": None,
        "integrity": {"ok": True, "problems": [], "subjects": []},
        "freshness": {
            "state": "fresh",
            "checked_at": "2026-10-10T00:00:00+00:00",
            "age_days": age,
            "valid_until": "2026-11-09",
            "max_age_days": 30,
            "retired_routes": [],
        },
        "routes": [],
        "origin": "local",
        "retirement_snapshot": "2026-12-23",
        "signature": "not checked here",
    }
    assert f"checked 2026-10-10, {text}; fresh until" in format_verify(report)
