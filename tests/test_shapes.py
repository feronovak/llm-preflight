"""`shapes.py` names the keys that the builders really write, and nothing loads it."""

import subprocess
import sys
from datetime import date

from llm_preflight import shapes
from llm_preflight.attestation import gate
from llm_preflight.decision import build_decision
from llm_preflight.metrics import summarize
from llm_preflight.plan import dry_run_plan
from llm_preflight.runner import run_benchmark
from llm_preflight.scan.audit import audit_source, audit_source_text

TODAY = date(2026, 1, 15)
CONFIG = {
    "prompt": "hi",
    "models": [{"provider": "mock", "model": "m", "mock_response": "ok"}],
}


def assert_shape(value, shape):
    assert shape.__required_keys__ <= value.keys()
    assert value.keys() <= shape.__required_keys__ | shape.__optional_keys__


def test_a_run_result_its_summary_and_decision_match_their_shapes():
    result = run_benchmark(CONFIG)

    assert_shape(result, shapes.Result)
    assert_shape(result["models"][0]["summary"], shapes.ModelSummary)
    assert_shape(result["models"][0]["warmup_summary"], shapes.ModelSummary)
    assert_shape(result["decision"], shapes.Decision)
    assert_shape(build_decision(result), shapes.Decision)
    assert_shape(summarize([], CONFIG["models"][0]), shapes.ModelSummary)


def test_a_plan_matches_its_shape():
    assert_shape(dry_run_plan(CONFIG, today=TODAY), shapes.Plan)
    assert_shape(dry_run_plan(CONFIG, today=TODAY, pricing_evidence=True), shapes.Plan)


def test_an_audit_and_its_references_match_their_shapes(tmp_path):
    source = tmp_path / "app.py"
    source.write_text('MODEL = "gpt-4o"\n', encoding="utf-8")

    for audit in (
        audit_source(tmp_path, TODAY),
        audit_source_text(source, 'MODEL = "gpt-4o"\n', TODAY),
    ):
        assert_shape(audit, shapes.AuditReport)
        assert_shape(audit["references"][0], shapes.AuditReference)


def test_a_gate_report_matches_its_shape(tmp_path):
    report = gate(tmp_path / "missing.yaml", [tmp_path], TODAY)

    assert_shape(report, shapes.GateReport)


def test_no_module_imports_the_shapes_at_run_time():
    script = (
        "import pkgutil, sys, llm_preflight\n"
        "for found in pkgutil.walk_packages(llm_preflight.__path__, 'llm_preflight.'):\n"
        "    if found.name not in ('llm_preflight.shapes', 'llm_preflight.__main__'):\n"
        "        __import__(found.name)\n"
        "print('llm_preflight.shapes' in sys.modules)\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )

    assert completed.stdout == "False\n"
