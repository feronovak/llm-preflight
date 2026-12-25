from llm_preflight.decision import build_decision, result_failed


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
