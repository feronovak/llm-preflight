"""Pin report sections no other test reads, so a refactor cannot move them."""

from datetime import date

from llm_preflight.reporting import (
    console_report,
    format_dry_run_plan,
    render_job_summary,
    render_report_html,
    report,
)


def _summary(**extra):
    return {
        "requests": 2,
        "successful": 2,
        "failed": 0,
        "success_rate": 1,
        "valid_output_rate": 1,
        "quality_score": 1,
        "latency_seconds": {"mean": 1, "p50": 1, "p95": 2},
        "ttft_seconds": {"p50": 0.5},
        "output_tokens_per_second": {"p50": None},
        "input_tokens": 10,
        "output_tokens": 5,
        "estimated_cost_usd": None,
        **extra,
    }


COVERAGE = {
    "summary": {"billable": 1, "priced": 0, "stale": 1, "exempt": 1},
    "models": [
        {
            "provider": "openai",
            "model": "old",
            "status": "stale",
            "source": "official snapshot",
            "as_of": "2026-01-01",
            "remediation": "Review the price.",
        },
        {
            "provider": "mock",
            "model": "fixture",
            "status": "priced",
            "pricing_exempt": True,
            "source": "synthetic fixture",
        },
    ],
}


def _result():
    return {
        "schema_version": 1,
        "benchmark": "pinned",
        "run_id": "abc",
        "timestamp": "2026-01-01T00:00:00+00:00",
        "prompt_sha256": "f" * 64,
        "models": [
            {
                "name": "old",
                "provider": "openai",
                "model": "old",
                "summary": _summary(contract_only_failures=1, consumer_rejections=2),
            }
        ],
        "pricing_coverage": COVERAGE,
    }


DIAGNOSTICS = [
    (
        "- old/config prompt: 1 contract-only failure(s); "
        "the declared consumer accepted the response."
    ),
    (
        "- old/config prompt: 2 consumer rejection(s); "
        "the declared consumer rejected the response and the run failed."
    ),
]

COVERAGE_SENTENCE = "0/1 billable selected models have dated current pricing."
ENTRY = "- openai/old (stale): Review the price."
EXEMPT = "1 mock fixture(s) are pricing-exempt."


def test_console_report_blocking_warnings_and_contract_diagnostics():
    rendered = console_report(_result())

    assert (
        "=== DECISION ===\n"
        "Decision: inconclusive (exit 3)\n"
        "Blocking warnings:\n"
        "- Pricing is stale for openai:old; "
        "resolve its pricing before using this result.\n"
        "- Legacy artifact: cost completeness is unverified.\n"
        "- Cost confidence is unknown; complete cost evidence is required.\n"
        "\n"
        "=== CONTRACT DIAGNOSTICS ===\n" + "\n".join(DIAGNOSTICS) + "\n"
        "\n"
        "=== EXECUTIVE SUMMARY ===\n"
        "- Decision: inconclusive.\n"
    ) in rendered


def test_console_report_without_contract_diagnostics():
    result = _result()
    result["models"][0]["summary"] = _summary()

    rendered = console_report(result)

    assert "CONTRACT DIAGNOSTICS" not in rendered
    assert "\n\n=== EXECUTIVE SUMMARY ===\n- Decision: inconclusive.\n" in rendered


def test_markdown_report_pricing_coverage_and_contract_diagnostics():
    assert (
        "\n## Pricing coverage\n\n"
        f"{COVERAGE_SENTENCE}\n{ENTRY}\n{EXEMPT}\n"
        "\n## Contract diagnostics\n\n" + "\n".join(DIAGNOSTICS) + "\n"
        "\n## Pass/fail dashboard\n"
    ) in report(_result())


def test_job_summary_and_html_pricing_provenance():
    assert (
        "Pricing provenance:\n"
        "- `openai/old`: stale; official provider snapshot; 2026-01-01\n"
        "- `mock/fixture`: priced; synthetic fixture data; undated\n"
        "\nLimitations:"
    ) in render_job_summary(_result())
    assert (
        "<h2>Pricing provenance</h2>\n"
        "<ul><li><code>openai/old</code>: stale; official provider snapshot; "
        "2026-01-01</li>"
        "<li><code>mock/fixture</code>: priced; synthetic fixture data; undated</li></ul>\n"
    ) in render_report_html(_result())


def test_dry_run_plan_names_exempt_fixtures_before_the_unpriced_models():
    plan = {
        "benchmark": "pinned",
        "models": [{"provider": "openai", "model": "old"}],
        "tests": ["config prompt"],
        "requests": 1,
        "possible_requests": 1,
        "retry_max_attempts": 1,
        "estimated_cost_usd": None,
        "maximum_estimated_cost_usd": None,
        "stop_on": None,
        "save_responses": "never",
        "pricing_warnings": [],
        "configuration_warnings": [],
        "pricing_coverage": COVERAGE,
    }

    assert (
        f"\nPricing coverage: {COVERAGE_SENTENCE}\n{EXEMPT}\n{ENTRY}\n"
    ) in format_dry_run_plan(plan, date(2026, 1, 2))
