import pytest

from llm_preflight.commands.common import result_exit_code
from llm_preflight.decision import (
    SELECTION_RULES,
    build_decision,
    model_failed,
    model_has_api_error,
    result_failed,
    selection_conflict,
)
from llm_preflight.pricing import pricing_coverage_report


def test_profiled_run_with_95_percent_valid_output_does_not_pass():
    result = {
        "models": [
            {
                "name": "candidate",
                "profiles": [
                    {
                        "name": "classification",
                        "summary": {
                            "requests": 20,
                            "failed": 0,
                            "valid_output_rate": 0.95,
                        },
                    }
                ],
            }
        ],
        "cost_confidence": "complete",
        "pricing_coverage": {"models": []},
    }

    assert result_failed(result) is True
    decision = build_decision(result)
    assert decision["state"] == "fail"
    assert decision["reason_code"] == "contract_failure"


def _result(*models):
    return {
        "models": list(models),
        "cost_confidence": "complete",
        "pricing_coverage": {"models": []},
    }


_CLEAN = {"requests": 2, "failed": 0, "valid_output_rate": 1}


@pytest.mark.parametrize(
    ("model", "failed"),
    [
        ({"summary": _CLEAN}, False),
        ({"summary": {"requests": 2, "failed": 0}}, False),
        ({"summary": {**_CLEAN, "failed": 1}}, True),
        ({"summary": {**_CLEAN, "requests": 0}}, True),
        ({"summary": {"failed": 0}}, True),
        ({}, True),
        ({"summary": {**_CLEAN, "valid_output_rate": 0.5}}, True),
        ({"summary": _CLEAN, "samples": [{"valid_output": False}]}, True),
        (
            {
                "summary": _CLEAN,
                "samples": [{"failure_category": "incompatible_catalog_type"}],
            },
            True,
        ),
        ({"profiles": [{"summary": _CLEAN}]}, False),
        ({"profiles": [{"summary": _CLEAN}, {"summary": {}}]}, True),
        ({"profiles": [{"summary": _CLEAN}, {}]}, True),
    ],
)
def test_every_caller_agrees_on_failed(model, failed):
    result = _result(model)

    assert model_failed(model) is failed
    assert result_failed(result) is failed
    assert build_decision(result)["state"] == ("fail" if failed else "pass")
    assert result_exit_code(result) == int(failed)


def test_no_models_is_not_a_pass():
    decision = build_decision(_result())

    assert decision["state"] == "inconclusive"
    assert decision["reason_code"] == "degraded_evidence"
    assert decision["blocking_warnings"] == ["No model was tested."]
    assert result_exit_code(_result()) == 3


@pytest.mark.parametrize(
    "model",
    [
        {"summary": {**_CLEAN, "valid_output_rate": None}},
        {"profiles": [{"summary": {**_CLEAN, "valid_output_rate": None}}]},
    ],
)
def test_null_rate_is_never_a_pass(model):
    result = _result(model)
    decision = build_decision(result)

    assert decision["state"] == "inconclusive"
    assert decision["reason_code"] == "degraded_evidence"
    assert decision["blocking_warnings"] == [
        "A valid output rate is null, so the output contract was not verified."
    ]
    assert model_failed(model) is False
    assert result_exit_code(result) == 3


def test_null_samples_are_read_as_none():
    assert build_decision(_result({"summary": _CLEAN, "samples": None}))["state"] == (
        "pass"
    )


def test_limited_last_tier_without_own_price_is_inconclusive():
    result = _result({"summary": _CLEAN})
    result["pricing_coverage"] = pricing_coverage_report(
        [
            {
                "provider": "openai_compatible",
                "model": "local",
                "pricing_tiers": [
                    {
                        "up_to_input_tokens": 1000,
                        "input_cost_per_million": 1,
                        "output_cost_per_million": 2,
                    }
                ],
            }
        ]
    )

    assert build_decision(result)["state"] == "inconclusive"


@pytest.mark.parametrize(("failed", "errored"), [(0, False), (1, True)])
def test_a_failed_request_in_any_profile_is_an_api_error(failed, errored):
    model = {"profiles": [{"summary": {"failed": 0}}, {"summary": {"failed": failed}}]}

    assert bool(model_has_api_error(model)) is errored


@pytest.mark.parametrize(
    ("selection", "rule"),
    [
        ({}, None),
        ({"migrationCheck": True}, None),
        ({"tests": "json", "prompt": None, "migrationCheck": False}, None),
        ({"prompt": "json"}, None),
        ({"migrationCheck": True, "tests": "json"}, 0),
        ({"migrationCheck": True, "prompt": "json"}, 0),
        ({"migrationCheck": True, "tests": "json", "prompt": "json"}, 0),
        ({"tests": "json", "prompt": "json"}, 1),
    ],
)
def test_selection_conflict_names_the_first_broken_rule(selection, rule):
    expected = None if rule is None else SELECTION_RULES[rule]

    assert selection_conflict(selection) == expected
