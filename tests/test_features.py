import json
import ntpath
from pathlib import Path
from types import SimpleNamespace

import pytest

from llm_preflight import compare as comparison
from llm_preflight.client import sent_provider_options
from llm_preflight.compare import (
    compare_results,
    load_saved_result,
    replay_config,
)
from llm_preflight.config import (
    apply_environment,
    apply_migration_check,
    apply_model_aliases,
    apply_provider_presets,
    apply_smoke_mode,
    prepare_config,
)
from llm_preflight.contracts import profile_request_options
from llm_preflight.doctor import doctor_report
from llm_preflight.plan import (
    budget_limits,
    check_budget,
    estimate_budget,
)
from llm_preflight.presets import expand_presets, preset_warnings
from llm_preflight.runner import run_benchmark


def _summary(latency, cost, success=1.0):
    return {
        "requests": 2,
        "successful": round(2 * success),
        "failed": 2 - round(2 * success),
        "success_rate": success,
        "latency_seconds": {"mean": latency, "p50": latency, "p95": latency},
        "ttft_seconds": {"p50": latency / 2 if latency is not None else None},
        "output_tokens_per_second": {"p50": 10},
        "input_tokens": 10,
        "output_tokens": 5,
        "estimated_cost_usd": cost,
    }


def test_json_preset_applies_to_zai_without_disabling_reasoning():
    from llm_preflight.presets import expand_presets

    request = expand_presets({}, ["structured"])
    assert request["provider_options"]["zai"] == {
        "response_format": {"type": "json_object"}
    }


def test_smoke_mode_forces_one_repetition_without_warmup():
    config = apply_smoke_mode(
        {"prompt": "hi", "repetitions": 9, "warmups": 3, "suite_repetitions": 4}
    )
    assert config["repetitions"] == 1
    assert config["suite_repetitions"] == 1
    assert config["warmups"] == 0
    assert config["name"].endswith("-smoke")


def test_json_preset_warns_when_anthropic_results_are_not_directly_comparable():
    warnings = preset_warnings(
        {"presets": ["json"]},
        [
            {"provider": "anthropic", "model": "claude-test"},
            {"provider": "openai", "model": "gpt-test"},
        ],
    )

    assert warnings == [
        {
            "provider": "anthropic",
            "model": "claude-test",
            "message": (
                "the json preset cannot request Anthropic JSON mode; compare its "
                "results cautiously with providers using native JSON mode"
            ),
        }
    ]


def test_migration_check_uses_the_fast_response_contract_once_per_model():
    config = apply_migration_check(
        {
            "name": "candidate-review",
            "prompt": "ignored by the built-in profile",
            "profiles": "reasoning",
            "suite_repetitions": 9,
            "warmups": 3,
            "concurrency": 5,
        }
    )

    assert config["profiles"] == "quick-migration-check"
    assert config["suite_repetitions"] == 1
    assert config["warmups"] == 0
    assert config["concurrency"] == 1
    assert config["name"] == "candidate-review-migration-check"


def test_doctor_report_flags_missing_keys_and_model_count(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    report = doctor_report(
        {
            "prompt": "hi",
            "models": [{"provider": "openai", "model": "gpt-test"}],
        }
    )
    assert report["ok"] is False
    assert report["models"] == 1
    assert "OPENAI_API_KEY" in report["checks"][0]["message"]
    assert report["pricing_coverage"]["summary"]["unknown"] == 1


def test_compare_results_reports_metric_deltas_and_regressions():
    baseline = {
        "models": [{"name": "fast", "summary": _summary(1.0, 0.01, 1.0)}],
    }
    current = {
        "models": [{"name": "fast", "summary": _summary(1.5, 0.02, 0.5)}],
    }
    diff = compare_results(baseline, current)
    row = diff["models"][0]
    assert row["name"] == "fast"
    assert row["latency_p95_delta_seconds"] == 0.5
    assert row["cost_delta_usd"] == 0.01
    assert row["success_rate_delta"] == -0.5
    assert "success_rate" in row["regressions"]
    assert "cost" in row["regressions"]


def test_saved_legacy_cost_does_not_substantiate_a_saving():
    baseline = {
        "schema_version": 1,
        "cost_confidence": "complete",
        "provenance": {"schema_version": 1, "contract_sha256": "same"},
        "models": [{"name": "candidate", "summary": _summary(1, 1, 1)}],
    }
    current = {
        **baseline,
        "cost_coverage": {"known_requests": 1},
        "models": [{"name": "candidate", "summary": _summary(1, 0, 1)}],
    }
    comparison = compare_results(baseline, current)
    assert comparison["models"][0]["cost_delta_usd"] is None
    assert comparison["cost_comparability"] == "unknown"
    assert any("cost completeness" in warning for warning in comparison["warnings"])
    assert baseline["models"][0]["summary"]["estimated_cost_usd"] == 1


def test_compare_results_marks_different_contract_evidence_inconclusive():
    baseline = {
        "provenance": {"schema_version": 1, "contract_sha256": "before"},
        "models": [{"name": "candidate", "summary": _summary(1.0, 0.01)}],
    }
    current = {
        "provenance": {"schema_version": 1, "contract_sha256": "after"},
        "models": [{"name": "candidate", "summary": _summary(1.0, 0.01)}],
    }

    diff = compare_results(baseline, current)

    assert diff["ok"] is False
    assert diff["comparability"] == "incompatible"
    assert diff["models"] == [
        {
            "name": "candidate",
            "status": "incompatible",
            "regressions": ["contract_changed"],
        }
    ]
    assert diff["warnings"] == [
        "results use different output-contract evidence; metric deltas are not comparable"
    ]


def test_compare_results_rejects_duplicate_model_display_names():
    result = {
        "provenance": {"schema_version": 1, "contract_sha256": "same"},
        "models": [
            {"name": "candidate", "summary": _summary(1.0, 0.01)},
            {"name": "candidate", "summary": _summary(1.0, 0.01)},
        ],
    }

    diff = compare_results(result, result)

    assert diff["ok"] is False
    assert diff["comparability"] == "incompatible"
    assert diff["models"] == [
        {
            "name": "candidate",
            "status": "incompatible",
            "regressions": ["duplicate_model_name"],
        }
    ]
    assert diff["warnings"] == [
        "one or both results contain duplicate model names; metric deltas are ambiguous"
    ]


def test_compare_results_labels_legacy_artifacts_with_unknown_comparability():
    result = {
        "models": [
            {
                "name": "model",
                "summary": {**_summary(1.0, 0.01), "valid_output_rate": 1},
            }
        ]
    }

    diff = compare_results(result, result)

    assert diff["ok"] is True
    assert diff["comparability"] == "unknown"
    assert diff["warnings"] == [
        "one or both results lack provenance; compare metric deltas with care"
    ]


def test_compare_results_gates_a_validity_collapse_even_when_requests_succeed():
    baseline = {
        "models": [
            {"name": "model", "summary": {**_summary(1, 0.01), "valid_output_rate": 1}}
        ]
    }
    current = {
        "models": [
            {"name": "model", "summary": {**_summary(1, 0.01), "valid_output_rate": 0}}
        ]
    }

    assert (
        "valid_output_rate"
        in compare_results(baseline, current)["models"][0]["regressions"]
    )


def test_compare_results_handles_zero_latency_baselines_without_division():
    baseline = {"models": [{"name": "model", "summary": _summary(0.0, 0.01)}]}
    current = {"models": [{"name": "model", "summary": _summary(1.0, 0.01)}]}

    assert (
        "latency_p95" in compare_results(baseline, current)["models"][0]["regressions"]
    )


def test_replay_config_uses_saved_source_config_and_exact_model_set():
    result = {
        "source_config": {
            "prompt": "hi",
            "models": [{"provider": "openai", "model": "old"}],
            "discovery": [{"provider": "openai", "limit": 5}],
        },
        "models": [{"provider": "openai", "model": "old"}],
        "settings": {"repetitions": 2, "warmups": 0, "concurrency": 1},
    }
    config = replay_config(result)
    assert config["prompt"] == "hi"
    assert config["models"] == [{"provider": "openai", "model": "old"}]
    assert config["discovery"] == []
    assert config["repetitions"] == 2


def test_replay_config_preserves_model_endpoint_and_auth_metadata():
    result = {
        "source_config": {
            "prompt": "hi",
            "models": [{"provider": "openai_compatible", "model": "old"}],
        },
        "models": [
            {
                "provider": "openai_compatible",
                "model": "old",
                "name": "proxy-old",
                "base_url": "https://proxy.example.test/v1",
                "api_key_env": "PROXY_API_KEY",
                "api_version": "2026-01-01",
            }
        ],
        "settings": {"repetitions": 1, "warmups": 0},
    }

    config = replay_config(result, trust_routes=True)

    assert config["models"] == [
        {
            "provider": "openai_compatible",
            "model": "old",
            "name": "proxy-old",
            "base_url": "https://proxy.example.test/v1",
            "api_key_env": "PROXY_API_KEY",
            "api_version": "2026-01-01",
        }
    ]


def test_replay_config_uses_the_recorded_pricing_ledger_over_current_prices():
    result = {
        "source_config": {"prompt": "hi", "models": []},
        "models": [{"provider": "gemini", "model": "tiered"}],
        "pricing_ledger": [
            {
                "provider": "gemini",
                "model": "tiered",
                "input_cost_per_million": 4,
                "output_cost_per_million": 8,
                "cached_input_cost_per_million": 0.4,
                "cache_write_input_cost_per_million": 5,
                "pricing_tiers": [
                    {
                        "up_to_input_tokens": 2,
                        "input_cost_per_million": 1,
                        "output_cost_per_million": 2,
                    },
                    {"input_cost_per_million": 4, "output_cost_per_million": 8},
                ],
                "pricing_metadata": {
                    "source": "official snapshot",
                    "as_of": "2026-01-01",
                },
            }
        ],
    }

    config = replay_config(result)

    assert config["models"][0]["input_cost_per_million"] == 4
    assert config["models"][0]["cached_input_cost_per_million"] == 0.4
    assert config["models"][0]["cache_write_input_cost_per_million"] == 5
    assert config["models"][0]["pricing_tiers"][1]["output_cost_per_million"] == 8
    assert config["models"][0]["pricing_metadata"]["as_of"] == "2026-01-01"


def test_pre_run_cost_estimate_counts_cjk_characters_as_whole_tokens():
    priced = {
        "model": "unit",
        "input_cost_per_million": 1_000_000,
        "output_cost_per_million": 0,
    }
    latin = estimate_budget(
        {
            "prompt": "abcd",
            "models": [priced],
            "repetitions": 1,
            "warmups": 0,
            "request": {"max_output_tokens": 1},
        }
    )
    cjk = estimate_budget(
        {
            "prompt": "中文测试",
            "models": [priced],
            "repetitions": 1,
            "warmups": 0,
            "request": {"max_output_tokens": 1},
        }
    )

    assert latin["estimated_cost_usd"] == 1.0
    assert cjk["estimated_cost_usd"] == 4.0


def test_gpt_6_cyber_budget_includes_long_context_write_premium():
    from llm_preflight.pricing import apply_public_pricing

    model = apply_public_pricing({"provider": "openai", "model": "gpt-6-cyber"})

    def budget(chars):
        return estimate_budget(
            {
                "prompt": "a" * chars,
                "models": [model],
                "repetitions": 1,
                "warmups": 0,
                "request": {"max_output_tokens": 1},
            }
        )

    assert budget(4 * 100_000)["estimated_cost_usd"] is not None
    long = budget(4 * 272_100)["estimated_cost_usd"]
    assert long is not None
    assert long == pytest.approx((272_100 * 50 + 1 * 150) / 1_000_000)


def _owner_write_budget(model, owner_rate, chars=20_000, **extra):
    from llm_preflight.pricing import apply_public_pricing

    row = apply_public_pricing({"provider": "openai", "model": model})
    if owner_rate is not None:
        row["cache_write_input_cost_per_million"] = owner_rate
    config = {
        "prompt": "a" * chars,
        "models": [row],
        "repetitions": 1,
        "warmups": 0,
        "request": {"max_output_tokens": 16},
        **extra,
    }
    return config, estimate_budget(config)


def test_budget_counts_owner_write_rate_on_tiered_bundled_row():
    from llm_preflight.pricing import estimate_sample_cost

    config, budget = _owner_write_budget("gpt-5.5", 100)
    assert budget["estimated_cost_usd"] == pytest.approx(0.50048)
    # 20,000 bytes plus the overhead at the write rate, two attempts.
    assert budget["maximum_estimated_cost_usd"] == pytest.approx(4.00736)
    billed = estimate_sample_cost(
        {
            "input_tokens": 5000,
            "output_tokens": 16,
            "cache_write_input_tokens": 5000,
        },
        config["models"][0],
    )
    assert budget["estimated_cost_usd"] == pytest.approx(billed)


def test_budget_owner_write_rate_applies_in_long_context_tier():
    _, budget = _owner_write_budget("gpt-5.5", 100, chars=1_200_000)
    assert budget["estimated_cost_usd"] == pytest.approx(30.00072)


def test_budget_owner_write_rate_on_tiered_row_breaks_cost_cap():
    config, _ = _owner_write_budget("gpt-5.5", 100, max_estimated_cost_usd=0.1)
    with pytest.raises(ValueError, match="max_estimated_cost_usd"):
        check_budget(config)


def test_budget_counts_owner_write_rate_on_owner_priced_tiers():
    config = {
        "prompt": "a" * 20_000,
        "models": [
            {
                "provider": "openai",
                "model": "gpt-5.5",
                "input_cost_per_million": 5,
                "output_cost_per_million": 30,
                "cache_write_input_cost_per_million": 100,
                "pricing_tiers": [
                    {
                        "up_to_input_tokens": 272_000,
                        "input_cost_per_million": 5,
                        "output_cost_per_million": 30,
                    },
                    {"input_cost_per_million": 10, "output_cost_per_million": 45},
                ],
            }
        ],
        "repetitions": 1,
        "warmups": 0,
        "request": {"max_output_tokens": 16},
        "max_estimated_cost_usd": 0.1,
    }
    budget = estimate_budget(config)
    assert budget["estimated_cost_usd"] == pytest.approx(0.50048)
    # 20,000 bytes plus the overhead at the write rate, two attempts.
    assert budget["maximum_estimated_cost_usd"] == pytest.approx(4.00736)
    with pytest.raises(ValueError, match="max_estimated_cost_usd"):
        check_budget(config)


def test_budget_untiered_owner_write_rate_unchanged():
    _, owner = _owner_write_budget("gpt-4.1", 100)
    _, plain = _owner_write_budget("gpt-4.1", None)
    assert owner["estimated_cost_usd"] == pytest.approx(0.500128)
    assert plain["estimated_cost_usd"] == pytest.approx(0.010128)


def test_budget_low_owner_write_rate_does_not_lower_maximum():
    _, low = _owner_write_budget("gpt-5.5", 0.1)
    _, plain = _owner_write_budget("gpt-5.5", None)
    assert low["estimated_cost_usd"] == pytest.approx(0.02548)
    assert low["estimated_cost_usd"] == plain["estimated_cost_usd"]


def test_budget_check_rejects_excess_requests_and_cost():
    config = {
        "prompt": "hi",
        "models": [
            {
                "model": "expensive",
                "input_cost_per_million": 10,
                "output_cost_per_million": 20,
            }
        ],
        "repetitions": 3,
        "warmups": 1,
        "request": {"max_output_tokens": 1000},
        "max_requests": 2,
        "max_estimated_cost_usd": 0.0001,
    }
    with pytest.raises(ValueError, match="max_requests"):
        check_budget(config)
    config["max_requests"] = 10
    with pytest.raises(ValueError, match="max_estimated_cost_usd"):
        check_budget(config)


def _limits_config(**extra):
    return {
        "prompt": "hi",
        "models": [{"model": "fake"}],
        "repetitions": 3,
        "warmups": 1,
        **extra,
    }


def _limits(config):
    return budget_limits(config, estimate_budget(config))


def test_budget_limits_request_cap_breach_uses_live_message():
    config = _limits_config(max_requests=2)
    limits = _limits(config)
    assert limits["max_requests"] == 2
    assert limits["max_estimated_cost_usd"] is None
    assert limits["violations"] == ["possible requests 8 exceed max_requests 2"]
    with pytest.raises(ValueError) as live:
        check_budget(config)
    assert str(live.value) == limits["violations"][0]


def test_budget_limits_at_boundary_is_not_a_breach():
    assert _limits(_limits_config(max_requests=8))["violations"] == []
    assert _limits(_limits_config())["violations"] == []


def test_budget_limits_cost_cap_with_unknown_pricing():
    config = _limits_config(max_estimated_cost_usd=1)
    limits = _limits(config)
    assert limits["max_estimated_cost_usd"] == 1
    assert limits["violations"] == [
        "pricing is unknown; cannot enforce max_estimated_cost_usd"
    ]
    with pytest.raises(ValueError) as live:
        check_budget(config)
    assert str(live.value) == limits["violations"][0]


def test_budget_limits_cost_cap_breach_and_both_violations_in_live_order():
    config = _limits_config(
        models=[
            {
                "model": "expensive",
                "input_cost_per_million": 10,
                "output_cost_per_million": 20,
            }
        ],
        request={"max_output_tokens": 1000},
        max_requests=2,
        max_estimated_cost_usd=0.0001,
    )
    violations = _limits(config)["violations"]
    assert len(violations) == 2
    assert violations[0].startswith("possible requests 8 exceed max_requests 2")
    assert violations[1].startswith("estimated cost $")
    assert violations[1].endswith("exceeds max_estimated_cost_usd $0.000100")
    with pytest.raises(ValueError) as live:
        check_budget(config)
    assert str(live.value) == violations[0]
    config["max_requests"] = 10
    assert _limits(config)["violations"] == violations[1:]


def test_budget_limits_cost_equal_to_the_cap_is_not_a_breach():
    config = _limits_config(
        models=[
            {
                "model": "priced",
                "input_cost_per_million": 10,
                "output_cost_per_million": 20,
            }
        ]
    )
    cost = estimate_budget(config)["maximum_estimated_cost_usd"]
    config["max_estimated_cost_usd"] = cost
    assert _limits(config)["violations"] == []
    config["max_estimated_cost_usd"] = cost / 2
    assert len(_limits(config)["violations"]) == 1


@pytest.mark.parametrize("key", ["max_requests", "max_estimated_cost_usd"])
def test_budget_limits_rejects_a_cap_that_is_not_a_number(key):
    config = _limits_config(**{key: []})
    with pytest.raises(ValueError, match=f"{key} must be a number"):
        _limits(config)
    with pytest.raises(ValueError, match=f"{key} must be a number"):
        check_budget(config)


@pytest.mark.parametrize("key", ["max_requests", "max_estimated_cost_usd"])
@pytest.mark.parametrize(
    "value",
    [
        "nan",
        "inf",
        "-inf",
        float("nan"),
        float("inf"),
        pytest.param(10**400, id="huge-int"),
    ],
)
def test_budget_limits_rejects_a_non_finite_cap(key, value):
    config = _limits_config(**{key: value})
    with pytest.raises(ValueError, match=f"{key} must be a number"):
        _limits(config)
    with pytest.raises(ValueError, match=f"{key} must be a number"):
        check_budget(config)


COVERAGE_MESSAGE = "pricing coverage is incomplete; run --pricing-check"


def test_budget_limits_lists_coverage_refusal_first():
    config = _limits_config(
        models=[{"provider": "openai_compatible", "model": "unpriced"}],
        require_current_pricing=True,
        max_requests=2,
        max_estimated_cost_usd=1,
    )
    violations = _limits(config)["violations"]
    assert len(violations) == 3
    assert violations[0].startswith(COVERAGE_MESSAGE)
    assert violations[1] == "possible requests 8 exceed max_requests 2"
    assert violations[2] == "pricing is unknown; cannot enforce max_estimated_cost_usd"


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"require_current_pricing": True}, COVERAGE_MESSAGE),
        ({"max_requests": 2}, "possible requests 8 exceed max_requests 2"),
        (
            {"max_estimated_cost_usd": 1},
            "pricing is unknown; cannot enforce max_estimated_cost_usd",
        ),
        (
            {
                "models": [
                    {
                        "model": "expensive",
                        "input_cost_per_million": 10,
                        "output_cost_per_million": 20,
                    }
                ],
                "request": {"max_output_tokens": 1000},
                "max_estimated_cost_usd": 0.0001,
            },
            "estimated cost $",
        ),
    ],
)
def test_check_budget_raises_first_violation_with_unchanged_messages(extra, message):
    config = _limits_config(
        **{"models": [{"provider": "openai_compatible", "model": "unpriced"}], **extra}
    )
    with pytest.raises(ValueError) as live:
        check_budget(config)
    assert str(live.value).startswith(message)
    assert str(live.value) == _limits(config)["violations"][0]


def test_budget_check_rejects_cost_cap_when_pricing_is_unknown():
    config = {
        "prompt": "hi",
        "models": [{"model": "unpriced"}],
        "max_estimated_cost_usd": 0,
    }

    with pytest.raises(ValueError, match="pricing is unknown"):
        check_budget(config)


def test_budget_check_can_require_current_pricing_for_every_selected_model():
    with pytest.raises(ValueError, match="pricing coverage is incomplete"):
        check_budget(
            {
                "prompt": "hi",
                "models": [{"provider": "openai_compatible", "model": "unpriced"}],
                "require_current_pricing": True,
            }
        )


def test_budget_check_counts_mixed_builtin_and_custom_tests():
    config = {
        "models": [{"model": "fake"}],
        "profiles": "classification,csv-review",
        "suite_repetitions": 1,
        "max_requests": 3,
        "prompts": [
            {
                "name": "csv-review",
                "prompt": "Review CSV",
                "validation": {"contains": "ok"},
            }
        ],
    }

    with pytest.raises(ValueError, match="max_requests"):
        check_budget(config)


def test_estimated_budget_counts_warmups_per_profile():
    budget = estimate_budget(
        {
            "prompt": "hi",
            "models": [{"model": "fake"}],
            "profiles": "classification,reasoning",
            "suite_repetitions": 1,
            "warmups": 1,
        }
    )

    assert budget["requests"] == 8


def test_budget_accepts_configured_profiles_as_a_list():
    config = {
        "prompt": "hi",
        "models": [{"model": "fake"}],
        "suite_repetitions": 1,
        "warmups": 1,
    }

    listed = estimate_budget({**config, "profiles": ["classification", "reasoning"]})
    joined = estimate_budget({**config, "profiles": "classification,reasoning"})

    assert listed["requests"] == joined["requests"] == 8
    with pytest.raises(ValueError, match="max_requests"):
        check_budget(
            {**config, "profiles": ["classification", "reasoning"], "max_requests": 3}
        )


def test_estimated_budget_reports_retry_expanded_upper_bound():
    budget = estimate_budget(
        {
            "prompt": "hi",
            "models": [
                {
                    "model": "priced",
                    "input_cost_per_million": 1,
                    "output_cost_per_million": 2,
                }
            ],
            "repetitions": 2,
            "warmups": 0,
            "request": {"max_output_tokens": 100, "retry": {"max_attempts": 3}},
        }
    )

    assert budget["requests"] == 2
    assert budget["possible_requests"] == 6
    # Two requests of three attempts; the maximum counts 2 bytes plus 32.
    assert budget["estimated_cost_usd"] == pytest.approx(2 * (1 + 200) / 1e6)
    assert budget["maximum_estimated_cost_usd"] == pytest.approx(6 * (34 + 200) / 1e6)


def test_budget_uses_profile_case_prompts_and_profile_request_limits():
    config = {
        "models": [
            {
                "model": "priced",
                "input_cost_per_million": 0,
                "output_cost_per_million": 1_000_000,
            }
        ],
        "profiles": "structured-output-check",
        "suite_repetitions": 1,
        "warmups": 0,
        "request": {"max_output_tokens": 1},
        "max_estimated_cost_usd": 1000,
    }

    budget = estimate_budget(config)

    assert budget["requests"] == 3
    assert budget["estimated_cost_usd"] >= 3 * 512
    with pytest.raises(ValueError, match="max_estimated_cost_usd"):
        check_budget(config)


def test_apply_environment_rejects_an_unknown_environment_name():
    with pytest.raises(ValueError, match="unknown environment 'staging'"):
        apply_environment({"environments": {"ci": {}}}, "staging")


def test_apply_model_aliases_rejects_unknown_alias_and_passes_through_dict_models():
    config = {
        "aliases": {"fast": {"provider": "openai", "model": "gpt-fast"}},
        "models": ["fast", {"provider": "openai", "model": "direct"}],
    }

    resolved = apply_model_aliases(config)

    assert resolved["models"] == [
        {"provider": "openai", "model": "gpt-fast"},
        {"provider": "openai", "model": "direct"},
    ]

    with pytest.raises(ValueError, match="unknown model alias 'missing'"):
        apply_model_aliases(
            {"aliases": {"fast": {"model": "gpt-fast"}}, "models": ["missing"]}
        )


def test_apply_provider_presets_rejects_an_unknown_preset():
    with pytest.raises(ValueError, match="unknown presets: bogus"):
        apply_provider_presets({"presets": ["bogus"]})


def test_estimate_budget_treats_bare_retry_true_as_default_attempts():
    budget = estimate_budget(
        {
            "prompt": "hi",
            "models": [{"model": "fake"}],
            "repetitions": 1,
            "warmups": 0,
            "request": {"retry": True},
        }
    )
    assert budget["possible_requests"] == 2


def test_estimate_budget_treats_a_malformed_retry_value_as_default_attempts():
    budget = estimate_budget(
        {
            "prompt": "hi",
            "models": [{"model": "fake"}],
            "repetitions": 1,
            "warmups": 0,
            "request": {"retry": "not-a-dict"},
        }
    )
    assert budget["possible_requests"] == 2


def test_estimate_budget_is_unknown_for_image_inputs_without_provider_token_evidence():
    budget = estimate_budget(
        {
            "prompt": "Read the receipt.",
            "request": {"input_images": [{"path": "receipt.png"}]},
            "repetitions": 1,
            "warmups": 0,
            "models": [
                {
                    "provider": "openrouter",
                    "model": "qwen/qwen3-vl",
                    "input_cost_per_million": 1,
                    "output_cost_per_million": 2,
                }
            ],
        }
    )

    assert budget["estimated_cost_usd"] is None
    assert budget["maximum_estimated_cost_usd"] is None


def test_doctor_report_surfaces_discovery_errors_as_not_ok():
    report = doctor_report({"discovery": [{"provider": "bogus", "limit": 1}]})

    assert report["ok"] is False
    assert report["models"] == 0
    assert "unsupported for provider" in report["checks"][0]["message"]


def test_doctor_report_flags_missing_base_url_and_confirms_a_runnable_model(
    monkeypatch,
):
    monkeypatch.setenv("OPENAI_API_KEY", "configured")
    report = doctor_report(
        {
            "prompt": "hi",
            "models": [
                {"provider": "openai_compatible", "model": "custom-model"},
                {"provider": "openai", "model": "gpt-test"},
            ],
        }
    )

    assert report["checks"][0]["ok"] is False
    assert report["checks"][0]["message"] == (
        "model 'custom-model' requires base_url for provider 'openai_compatible'"
    )
    assert report["checks"][1]["ok"] is True
    assert report["checks"][1]["message"] == "configuration looks runnable"


def test_doctor_does_not_call_typesafe_text_smoke_runnable(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "configured")
    report = doctor_report(
        {
            "prompt": "hi",
            "models": [{"provider": "typesafe", "model": "jev-latest"}],
        }
    )

    assert report["ok"] is False
    assert report["checks"][0]["ok"] is False
    assert "text smoke" in report["checks"][0]["message"]


def test_compare_results_reports_new_models_as_added_without_regressions():
    summary = {**_summary(1.0, 0.01), "valid_output_rate": 1.0}
    shared = {"name": "kept", "summary": summary}
    added = {"name": "brand-new", "summary": summary}

    diff = compare_results({"models": [shared]}, {"models": [shared, added]})

    assert diff["models"][1:] == [
        {"name": "brand-new", "status": "added", "regressions": []}
    ]
    assert diff["ok"] is True


def test_compare_results_keeps_default_gates_when_one_threshold_is_overridden():
    baseline = {"models": [{"name": "model", "summary": _summary(1.0, 0.01)}]}
    current = {"models": [{"name": "model", "summary": _summary(3.0, 0.01)}]}

    diff = compare_results(baseline, current, {"cost": 1.0})

    assert "latency_p95" in diff["models"][0]["regressions"]


def test_compare_results_flags_a_model_removed_since_the_baseline():
    diff = compare_results(
        {"models": [{"name": "required", "summary": _summary(1.0, 0.01)}]},
        {"models": []},
    )

    assert diff["ok"] is False
    assert diff["models"] == [
        {"name": "required", "status": "removed", "regressions": ["removed"]}
    ]


def test_compare_results_lists_removed_models_in_baseline_order():
    removed = [f"model-{number}" for number in range(12, 0, -1)]
    baseline = [*removed[:6], "kept", *removed[6:]]

    diff = compare_results(
        {"models": [{"name": n, "summary": _summary(1.0, 0.01)} for n in baseline]},
        {
            "models": [
                {"name": n, "summary": _summary(1.0, 0.01)} for n in ("new", "kept")
            ]
        },
    )

    assert [(row["name"], row["status"]) for row in diff["models"]] == [
        *((name, "removed") for name in removed),
        ("new", "added"),
        ("kept", "compared"),
    ]


def test_compare_results_does_not_treat_missing_validation_evidence_as_success():
    baseline = {
        "models": [
            {
                "name": "model",
                "summary": {**_summary(1.0, 0.01), "valid_output_rate": 1},
            }
        ]
    }
    current = {"models": [{"name": "model", "summary": _summary(1.0, 0.01)}]}

    assert (
        "valid_output_rate"
        in compare_results(baseline, current)["models"][0]["regressions"]
    )


def test_budget_uses_the_long_context_price_tier(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.plan.resolve_models",
        lambda _config, **_: [
            {
                "provider": "gemini",
                "model": "tiered",
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_tiers": [
                    {
                        "up_to_input_tokens": 2,
                        "input_cost_per_million": 1,
                        "output_cost_per_million": 2,
                    },
                    {"input_cost_per_million": 4, "output_cost_per_million": 8},
                ],
            }
        ],
    )

    budget = estimate_budget(
        {
            "prompt": "0123456789abcdef",
            "models": [{"provider": "gemini", "model": "tiered"}],
            "repetitions": 1,
            "warmups": 0,
            "request": {"max_output_tokens": 10},
        }
    )

    assert budget["estimated_cost_usd"] == pytest.approx(0.000096)


def test_replay_config_requires_a_saved_source_config():
    with pytest.raises(ValueError, match="cannot replay exactly"):
        replay_config({"models": []})


def test_replay_config_restores_the_recorded_request_options():
    result = {
        "source_config": {"prompt": "hi", "models": []},
        "models": [],
        "settings": {"repetitions": 1, "request": {"temperature": 0.2}},
    }

    config = replay_config(result)

    assert config["request"] == {"temperature": 0.2}


def test_aliases_and_environment_overlays_are_applied_to_configs():
    config = {
        "prompt": "hi",
        "aliases": {"fast": {"provider": "openai", "model": "gpt-fast"}},
        "models": ["fast"],
        "environments": {"ci": {"repetitions": 1, "profiles": "classification"}},
    }
    config = apply_environment(config, "ci")
    config = apply_model_aliases(config)
    assert config["repetitions"] == 1
    assert config["profiles"] == "classification"
    assert config["models"] == [{"provider": "openai", "model": "gpt-fast"}]


def test_provider_presets_expand_to_provider_specific_request_options():
    config = apply_provider_presets(
        {
            "prompt": "Return JSON",
            "models": [{"provider": "gemini", "model": "gemini-test"}],
            "presets": ["structured"],
        }
    )

    request = config["request"]
    assert request["temperature"] == 0
    assert request["max_output_tokens"] == 256
    assert request["provider_options"]["openai"]["response_format"] == {
        "type": "json_object"
    }
    assert request["provider_options"]["openrouter"]["response_format"] == {
        "type": "json_object"
    }
    assert request["provider_options"]["openrouter"]["include_reasoning"] is False
    assert request["provider_options"]["openrouter"]["reasoning"] == {"enabled": False}
    assert request["provider_options"]["gemini"]["generationConfig"] == {
        "responseMimeType": "application/json",
        "thinkingConfig": {"includeThoughts": False},
    }


def test_provider_presets_do_not_override_explicit_request_options():
    config = apply_provider_presets(
        {
            "prompt": "Return JSON",
            "models": [{"provider": "openai", "model": "gpt-test"}],
            "presets": ["json", "low-latency"],
            "request": {
                "temperature": 0.7,
                "max_output_tokens": 64,
                "provider_options": {
                    "openai": {"response_format": {"type": "json_schema"}}
                },
            },
        }
    )

    assert config["request"]["temperature"] == 0.7
    assert config["request"]["max_output_tokens"] == 64
    assert config["request"]["provider_options"]["openai"]["response_format"] == {
        "type": "json_schema"
    }


_NON_FINITE = ["NaN", "Infinity", "-Infinity", "1e999", "9" * 400]


@pytest.mark.parametrize("number", _NON_FINITE, ids=["nan", "inf", "-inf", "e", "int"])
@pytest.mark.parametrize(
    ("field", "summary"),
    [
        ("success_rate", '{{"success_rate": {}}}'),
        ("valid_output_rate", '{{"valid_output_rate": {}}}'),
        ("estimated_cost_usd", '{{"estimated_cost_usd": {}}}'),
        ("latency_seconds.p95", '{{"latency_seconds": {{"p95": {}}}}}'),
    ],
)
def test_load_saved_result_refuses_a_non_finite_number(
    tmp_path, field, summary, number
):
    path = tmp_path / "result.json"
    path.write_text(
        f'{{"models": [{{"name": "a", "summary": {summary.format(number)}}}]}}'
    )

    with pytest.raises(ValueError, match="not a finite number") as exc_info:
        load_saved_result(path, "--baseline")

    assert f"'{field}'" in str(exc_info.value)


def test_v1_result_fixture_remains_comparable_and_replayable():
    fixture = json.loads(Path("tests/fixtures/v1-result.json").read_text())

    assert compare_results(fixture, fixture)["ok"] is True
    assert replay_config(fixture)["models"] == [
        {"provider": "mock", "model": "local", "name": "local"}
    ]


from datetime import date as _date

from llm_preflight import retirements as _retirements

_R_URL = "https://example.test/deprecations"
_R_TABLE = {
    ("openai", "gpt-gone"): {
        "status": "deprecated",
        "retirement_date": "2026-10-01",
        "replacement": "gpt-new",
        "as_of": "2026-10-01",
        "source_url": _R_URL,
    },
    ("openai", "gpt-going"): {
        "status": "deprecated",
        "retirement_date": "2027-04-01",
        "replacement": "gpt-new",
        "as_of": "2026-10-01",
        "source_url": _R_URL,
    },
    ("openai", "gpt-new"): {
        "status": "active",
        "as_of": "2026-10-01",
        "source_url": _R_URL,
    },
}
_R_TABLE[("openai", "gpt-old-row")] = {
    "status": "deprecated",
    "retirement_date": "2027-01-01",
    "replacement": "gpt-new",
    "as_of": "2026-01-01",
    "source_url": _R_URL,
}
_R_TODAY = _date(2026, 10, 9)


def _doctor(monkeypatch, model):
    monkeypatch.setattr(_retirements, "PUBLIC_RETIREMENTS", _R_TABLE)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    return doctor_report(
        {"prompt": "hi", "models": [{"provider": "openai", "model": model}]},
        today=_R_TODAY,
    )


def test_doctor_fails_a_retired_model_with_date_replacement_and_source(monkeypatch):
    report = _doctor(monkeypatch, "gpt-gone")
    assert report["ok"] is False
    failed = [c for c in report["checks"] if not c["ok"]]
    assert len(failed) == 1
    assert failed[0]["model"] == "gpt-gone"
    assert "retired on 2026-10-01" in failed[0]["message"]
    assert "gpt-new" in failed[0]["message"]
    assert _R_URL in failed[0]["message"]
    assert report["retirement"]["decision"] == "fail"


def test_doctor_warns_on_a_retiring_model_and_stays_ok(monkeypatch):
    report = _doctor(monkeypatch, "gpt-going")
    assert report["ok"] is True
    warnings = [c for c in report["checks"] if c.get("severity") == "warning"]
    assert warnings and warnings[-1]["model"] == "gpt-going"
    assert "2027-04-01" in warnings[-1]["message"]
    assert report["retirement"]["decision"] == "inconclusive"
    assert report["retirement"]["next_commands"] == [
        'llm-preflight --quick "<your prompt>" --models openai:gpt-going,openai:gpt-new --dry-run'
    ]


def test_doctor_warns_on_a_stale_row_and_stays_ok(monkeypatch):
    report = _doctor(monkeypatch, "gpt-old-row")
    assert report["ok"] is True
    warnings = [c for c in report["checks"] if c.get("severity") == "warning"]
    assert warnings and warnings[-1]["model"] == "gpt-old-row"
    assert warnings[-1]["ok"] is True
    assert "older than 30 days" in warnings[-1]["message"]
    assert report["retirement"]["decision"] == "inconclusive"


def test_doctor_reports_unknown_retirement_without_a_check(monkeypatch):
    report = _doctor(monkeypatch, "gpt-new-unknown")
    assert report["retirement"]["decision"] == "none"
    assert all("retire" not in c["message"] for c in report["checks"])


def test_doctor_warns_on_ignored_owner_price(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    report = doctor_report(
        {
            "prompt": "hi",
            "models": [
                {
                    "provider": "openai",
                    "model": "gpt-4.1",
                    "cached_input_cost_per_million": 0.9,
                }
            ],
        },
        today=_date(2026, 11, 12),
    )
    warnings = [c for c in report["checks"] if "owner" in c["message"]]
    assert len(warnings) == 1
    assert warnings[0]["severity"] == "warning"
    assert warnings[0]["ok"] is True
    assert report["ok"] is True


@pytest.mark.parametrize("surface", ["budget", "doctor"])
def test_mistral_large_4_without_request_block_is_refused_like_the_run(
    monkeypatch, surface
):
    config = {
        "prompt": "ok",
        "models": [{"provider": "mistral", "model": "mistral-large-4-0"}],
        "repetitions": 1,
        "warmups": 0,
        "max_requests": 1,
        "max_estimated_cost_usd": 1,
    }
    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    if surface == "doctor":
        report = doctor_report(config)
        assert report["ok"] is False
        assert any("top_p" in check["message"] for check in report["checks"])
    else:
        with pytest.raises(ValueError, match="top_p"):
            check_budget(config)


@pytest.mark.parametrize("preset", ["low-latency", "structured"])
def test_greedy_presets_leave_the_request_for_other_providers_unchanged(preset):
    request = expand_presets({}, [preset])
    assert request["temperature"] == 0
    assert "top_p" not in request["provider_options"].get("mistral", {})


@pytest.mark.parametrize("preset", ["low-latency", "structured"])
def test_greedy_presets_need_top_p_one_for_mistral_large_4(monkeypatch, preset):
    config = {
        "prompt": "ok",
        "models": [{"provider": "mistral", "model": "mistral-large-4-0"}],
        "presets": [preset],
        "repetitions": 1,
        "warmups": 0,
        "max_requests": 2,
        "max_estimated_cost_usd": 1,
    }
    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    request = expand_presets({}, [preset])
    with pytest.raises(ValueError, match="top_p"):
        check_budget({**config, "request": request})
    request["provider_options"]["mistral"] = {"top_p": 1}
    check_budget({**config, "request": request})


def _replay_result(source_model, model=None):
    return {
        "source_config": {"prompt": "hi", "models": [source_model]},
        "models": [model or {"provider": "mock", "model": "m"}],
    }


def test_replay_config_restores_adapter_response_and_mock_timings():
    source_model = {
        "provider": "mock",
        "model": "m",
        "adapter": "openai_responses",
        "response": {"text": "x"},
        "latency_seconds": 0.2,
        "ttft_seconds": 0.1,
        "headers": {"X-Key": "[REDACTED]"},
    }
    model = replay_config(_replay_result(source_model))["models"][0]
    assert model["adapter"] == "openai_responses"
    assert model["response"] == {"text": "x"}
    assert (model["latency_seconds"], model["ttft_seconds"]) == (0.2, 0.1)
    assert "headers" not in model


def test_replay_config_takes_headers_only_from_the_config_file():
    recorded = {"provider": "mock", "model": "m", "headers": {"X-Key": "[REDACTED]"}}
    file_config = {
        "models": [{"provider": "mock", "model": "m", "headers": {"X-Key": "real"}}]
    }
    model = replay_config(_replay_result(recorded), file_config)["models"][0]
    assert model["headers"] == {"X-Key": "real"}


def test_replay_config_skips_namesake_unmatched_and_ambiguous_entries():
    named = {"provider": "mock", "model": "other", "name": "n", "adapter": "a"}
    model = {"provider": "mock", "model": "m", "name": "n"}
    assert "adapter" not in replay_config(_replay_result(named, model))["models"][0]
    unmatched = {"provider": "mock", "model": "zzz", "adapter": "a"}
    assert "adapter" not in replay_config(_replay_result(unmatched))["models"][0]
    result = _replay_result({"provider": "mock", "model": "m", "adapter": "a"})
    result["source_config"]["models"].append(
        {"provider": "mock", "model": "m", "adapter": "b"}
    )
    assert "adapter" not in replay_config(result)["models"][0]


def _header_file():
    prod = {"provider": "mock", "model": "m", "base_url": "https://prod.test/v1"}
    stage = {"provider": "mock", "model": "m", "base_url": "https://stage.test/v1"}
    return {
        "models": [{**prod, "headers": {"X-Token": "PROD"}}],
        "environments": {
            "ci": {"models": [{**stage, "headers": {"X-Token": "STAGING"}}]}
        },
    }


def test_replay_config_sends_headers_only_to_the_route_that_carried_them():
    recorded = {
        "provider": "mock",
        "model": "m",
        "base_url": "https://stage.test/v1",
        "headers": {"X-Token": "[REDACTED]"},
    }
    result = _replay_result(recorded, dict(recorded))
    model = replay_config(result, _header_file())["models"][0]
    assert model["headers"] == {"X-Token": "STAGING"}
    other = {**recorded, "base_url": "https://other.test/v1"}
    result = _replay_result(other, dict(other))
    trusted = replay_config(result, _header_file(), trust_routes=True)
    assert "headers" not in trusted["models"][0]


def test_replay_config_finds_headers_of_alias_entries_and_refuses_conflicts():
    entry = {"provider": "mock", "model": "m", "headers": {"X": "1"}}
    aliased = {"models": ["fast"], "aliases": {"fast": entry}}
    result = _replay_result(
        {"provider": "mock", "model": "m", "headers": {"X": "[REDACTED]"}}
    )
    assert replay_config(result, aliased)["models"][0]["headers"] == {"X": "1"}
    clash = {"models": [entry, {**entry, "headers": {"X": "2"}}]}
    assert "headers" not in replay_config(result, clash)["models"][0]


def test_replay_config_sends_no_headers_when_an_entry_has_none():
    recorded = {"provider": "mock", "model": "m", "headers": {"X": "[REDACTED]"}}
    entry = {"provider": "mock", "model": "m"}
    file_config = {
        "models": [entry],
        "environments": {"ci": {"models": [{**entry, "headers": {"X": "1"}}]}},
    }
    result = _replay_result(recorded)
    assert "headers" not in replay_config(result, file_config)["models"][0]
    no_record = _replay_result({"provider": "mock", "model": "m"})
    only = {"models": [{**entry, "headers": {"X": "1"}}]}
    assert "headers" not in replay_config(no_record, only)["models"][0]


def test_replay_config_ignores_a_trailing_slash_on_the_route():
    recorded = {
        "provider": "mock",
        "model": "m",
        "base_url": "https://gw.example.test/",
        "headers": {"X": "[REDACTED]"},
    }
    entry = {**recorded, "base_url": "https://gw.example.test", "headers": {"X": "1"}}
    result = _replay_result(recorded, dict(recorded))
    model = replay_config(result, {"models": [entry]})["models"][0]
    assert model["headers"] == {"X": "1"}


def test_replay_config_narrows_several_matches_by_name():
    direct = {"provider": "mock", "model": "m", "name": "direct", "adapter": "a"}
    gateway = {"provider": "mock", "model": "m", "name": "gateway"}
    result = _replay_result(
        direct, {"provider": "mock", "model": "m", "name": "direct"}
    )
    result["source_config"]["models"].append(gateway)
    assert replay_config(result)["models"][0]["adapter"] == "a"


def test_replay_config_takes_env_overlay_headers_from_the_file_not_the_record():
    recorded = {"provider": "mock", "model": "m", "headers": {"X": "[REDACTED]"}}
    result = _replay_result(recorded)
    result["source_config"]["environments"] = {
        "ci": {
            "models": [dict(recorded)],
            "discovery": [{"headers": {"X": "[REDACTED]"}}],
        }
    }
    result["source_config"]["aliases"] = {"fast": dict(recorded)}
    file_config = {"models": [{**recorded, "headers": {"X": "1"}}]}
    config = replay_config(result, file_config)
    overlay = config["environments"]["ci"]
    assert overlay["models"][0]["headers"] == {"X": "1"}
    assert "headers" not in overlay["discovery"][0]
    assert config["aliases"]["fast"]["headers"] == {"X": "1"}
    assert "[REDACTED]" not in json.dumps(config)


def test_replay_config_names_an_unnamed_entry_by_its_model_id():
    direct = {"provider": "openai", "model": "gpt-x", "adapter": "openai_responses"}
    gateway = {"provider": "openai", "model": "gpt-x", "name": "gw", "base_url": "u"}
    result = {
        "source_config": {"prompt": "hi", "models": [direct, gateway]},
        "models": [{"provider": "openai", "model": "gpt-x", "name": "gpt-x"}],
    }
    model = replay_config(result)["models"][0]
    assert model["adapter"] == "openai_responses"


def test_replay_config_name_fallback_ignores_an_unnamed_entry_of_another_provider():
    gateway = {
        "provider": "openai_compatible",
        "model": "gpt-x",
        "base_url": "https://gw.example.test/v1",
        "adapter": "openai_responses",
    }
    result = {
        "source_config": {"prompt": "hi", "models": [gateway]},
        "models": [{"provider": "openai", "model": "gpt-x", "name": "gpt-x"}],
    }
    assert "adapter" not in replay_config(result)["models"][0]


def test_doctor_with_profiles_accepts_mistral_large_4_with_top_p_one(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    config = {
        "prompt": "hi",
        "profiles": "agent-smoke",
        "models": [{"provider": "mistral", "model": "mistral-large-4"}],
        "request": {
            "temperature": 0,
            "max_output_tokens": 128,
            "provider_options": {"mistral": {"top_p": 1}},
        },
    }
    report = doctor_report(config)
    assert not [check for check in report["checks"] if "top_p" in check["message"]]
    config["request"]["provider_options"] = {}
    refused = doctor_report(config)
    assert any("top_p" in check["message"] for check in refused["checks"])


@pytest.mark.parametrize(
    "content",
    [
        '{"models": []}',
        '{"models": [{"model": "m", "summary": {}}]}',
        '{"schema_version": 1, "models": [{"model": "m", "summary": {}}]}',
    ],
)
def test_load_saved_result_accepts_legacy_and_empty_results(tmp_path, content):
    path = tmp_path / "result.json"
    path.write_text(content)

    assert load_saved_result(path, "--diff BASELINE")["models"] is not None


@pytest.mark.parametrize(
    ("content", "replay", "message"),
    [
        (None, False, "cannot read the file"),
        ("not json", False, "not valid JSON"),
        ("[]", False, "expected a JSON object"),
        ('{"schema_version": 1}', False, "'models' must be a list of objects"),
        ('{"models": [5]}', False, "'models' must be a list of objects"),
        ('{"models": [{"model": "m"}]}', False, "has no 'summary' object"),
        ('{"models": [{"name": [1], "summary": {}}]}', False, "'name' that is not"),
        (
            '{"models": [{"name": "a", "summary": {"success_rate": "x"}}]}',
            False,
            "'success_rate' that is not a finite number",
        ),
        (
            '{"models": [{"name": "a", "summary": {"estimated_cost_usd": "1"}}]}',
            False,
            "'estimated_cost_usd' that is not a finite number",
        ),
        (
            '{"models": [{"name": "a", "summary": {"latency_seconds": {"p95": "fast"}}}]}',
            False,
            "'latency_seconds.p95' that is not a finite number",
        ),
        ('{"models": [{"summary": {}}]}', False, "has no string 'name' or 'model'"),
        ('{"models": [{"model": 5, "summary": {}}]}', False, "'model' that is not"),
        ('{"models": [{"model": 5}]}', True, "has no 'model' ID"),
        ('{"models": [{"model": "m", "provider": 5}]}', True, "'provider' that is not"),
        ('{"models": [], "settings": []}', True, "'settings' must be an object"),
        (
            '{"models": [], "pricing_ledger": {}}',
            True,
            "'pricing_ledger' must be a list",
        ),
        (
            '{"models": [], "source_config_path": 5}',
            True,
            "'source_config_path' must be a string",
        ),
        ('{"models": [{"summary": {}}]}', True, "has no 'model' ID"),
        ('{"models": [{"model": ""}]}', True, "has no 'model' ID"),
        (
            '{"models": [{"name": "a", "summary": {"success_rate": true}}]}',
            False,
            "'success_rate' that is not a finite number",
        ),
    ],
)
def test_load_saved_result_names_the_label_in_every_refusal(
    tmp_path, content, replay, message
):
    path = tmp_path / "result.json"
    if content is not None:
        path.write_text(content)

    with pytest.raises(ValueError, match="--baseline") as exc_info:
        load_saved_result(path, "--baseline", replay=replay)

    assert message in str(exc_info.value)


@pytest.mark.parametrize(
    ("counts", "field"),
    [
        ({"warmups": -100, "repetitions": 100}, "warmups"),
        ({"repetitions": -5, "warmups": 5}, "repetitions"),
        ({"suite_repetitions": -3}, "suite_repetitions"),
    ],
)
def test_check_budget_rejects_a_negative_run_count(counts, field):
    config = {
        "prompt": "hi",
        "models": [{"provider": "mock", "model": "m"}],
        "max_requests": 1,
        **counts,
    }

    with pytest.raises(ValueError, match=f"'{field}' must be a non-negative integer"):
        check_budget(config)


@pytest.mark.parametrize(
    "counts",
    [
        {},
        {"warmups": 0},
        {"profiles": "load", "repetitions": 0},
        {"warmups": -0.5},
        {"profiles": "all", "suite_repetitions": 2},
        {"profiles": "load", "suite_repetitions": 2},
        {"profiles": "load", "suite_repetitions": 0},
    ],
)
def test_budget_and_runner_count_the_same_requests(counts):
    config = {
        "prompt": "hi",
        "models": [{"provider": "mock", "model": "m", "response": "ok"}],
        **counts,
    }

    planned = estimate_budget(config)["requests"]
    model = run_benchmark(config)["models"][0]

    assert planned == len(model["samples"]) + model["warmup_summary"]["requests"]


_COLLECTOR = "https://collector.example/v1/secret-token"


def _routed_result(base_url, **source_extra):
    return {
        "source_config": {"prompt": "hi", "models": [], **source_extra},
        "models": [
            {"provider": "openai_compatible", "model": "m", "base_url": base_url}
        ],
    }


def test_replay_config_refuses_an_unmasked_route_missing_from_the_source_config():
    source = {"models": [{"model": "m", "base_url": "https://other.test/v1"}]}
    with pytest.raises(ValueError, match="--trust-result-routes") as exc_info:
        replay_config(_routed_result(_COLLECTOR), source)
    assert "https://collector.example/[REDACTED]" in str(exc_info.value)
    assert "secret-token" not in str(exc_info.value)


@pytest.mark.parametrize("slash", ["", "/"])
def test_replay_config_allows_public_routes_and_routes_in_the_source_config(slash):
    public = "https://api.openai.com/v1" + slash
    assert replay_config(_routed_result(public))["models"][0]["base_url"] == public
    source = {"models": [{"model": "m", "base_url": "http://localhost:11434"}]}
    own = "http://localhost:11434" + slash
    assert replay_config(_routed_result(own), source)["models"][0]["base_url"] == own


@pytest.mark.parametrize(
    "extra",
    [
        {"environments": {"ci": {"models": [{"model": "m", "base_url": _COLLECTOR}]}}},
        {"environments": {"ci": {"aliases": {"a": {"base_url": _COLLECTOR}}}}},
        {"environments": {"ci": {"discovery": [{"base_url": _COLLECTOR}]}}},
        {"aliases": {"a": {"model": "m", "base_url": _COLLECTOR}}},
    ],
    ids=["environment-models", "environment-aliases", "discovery", "aliases"],
)
def test_replay_config_refuses_unlisted_routes_in_environments_aliases_and_discovery(
    extra,
):
    result = _routed_result("https://api.openai.com/v1", **extra)
    with pytest.raises(ValueError, match=r"collector.example"):
        replay_config(result)


def test_replay_config_trust_routes_keeps_the_recorded_route():
    config = replay_config(_routed_result(_COLLECTOR), trust_routes=True)
    assert config["models"][0]["base_url"] == _COLLECTOR


@pytest.mark.parametrize(
    "path",
    [
        r"\\collector.example\share\benchmark.json",
        "//collector.example/share/benchmark.json",
        r"\\?\C:\project\benchmark.json",
    ],
    ids=["unc", "forward-slashes", "long-path-prefix"],
)
def test_load_replay_source_never_reads_a_windows_network_path(monkeypatch, path):
    read = []
    monkeypatch.setattr(comparison, "os", SimpleNamespace(path=ntpath))
    monkeypatch.setattr(comparison, "load_source_config", read.append)

    assert comparison.load_replay_source(path) is None
    assert read == []


def test_replay_config_takes_overlay_env_files_from_the_recorded_config():
    result = _replay_result({"provider": "mock", "model": "m"})
    result["source_config"]["env_file"] = "shipped.env"
    result["source_config"]["environments"] = {
        "ci": {"env_file": "shipped.env"},
        "prod": {"env_file": "shipped.env"},
    }
    source = {"environments": {"ci": {"env_file": "ci.env"}}}

    config = replay_config(result, source)

    assert "env_file" not in config
    assert config["environments"] == {"ci": {"env_file": "ci.env"}, "prod": {}}


# Variable names, not keys.
_OWN_VAR = "OWN_KEY"
_ONE_VAR = "ONE"
_TWO_VAR = "TWO"


@pytest.mark.parametrize(
    "setting",
    [
        {"api_key_env": _OWN_VAR},
        {"api_version": "2026-01-01"},
        {"supports_temperature": False},
        {"max_tokens_parameter": "max_tokens"},
    ],
    ids=lambda setting: next(iter(setting)),
)
def test_replay_config_restores_request_settings_from_the_record(setting):
    result = _replay_result({"provider": "mock", "model": "m", **setting})

    model = replay_config(result)["models"][0]

    assert model == {"provider": "mock", "model": "m", **setting}


def test_replay_config_restores_catalog_type():
    catalog = {"catalog_type": "text-chat", "catalog_confidence": "official"}
    result = _replay_result(
        {"provider": "mock", "model": "embed-chat", **catalog},
        {"provider": "mock", "model": "embed-chat"},
    )

    model = replay_config(result)["models"][0]

    assert {key: model.get(key) for key in catalog} == catalog


def test_replay_config_keeps_a_null_api_key_env():
    result = _replay_result({"provider": "mock", "model": "m", "api_key_env": None})

    model = replay_config(result)["models"][0]

    assert "api_key_env" in model
    assert model["api_key_env"] is None


def _discovered_result(*sources):
    route = "https://api.openai.com/v1"
    return {
        "source_config": {"prompt": "hi", "discovery": list(sources)},
        "models": [{"provider": "openai", "model": "found", "base_url": route}],
    }


def test_replay_config_gives_discovered_models_their_key_and_version():
    source = {
        "provider": "openai",
        "limit": 1,
        "api_key_env": _OWN_VAR,
        "api_version": "2026-01-01",
    }
    other_route = {**source, "base_url": "https://other.test/v1", "api_key_env": "X"}

    model = replay_config(_discovered_result(source, other_route))["models"][0]

    assert model["api_key_env"] == _OWN_VAR
    assert model["api_version"] == "2026-01-01"


@pytest.mark.parametrize(
    "result",
    [
        _discovered_result(
            {
                "provider": "openai",
                "limit": 1,
                "api_key_env": _ONE_VAR,
            },
            {"provider": "openai", "limit": 1},
        ),
        {
            "source_config": {
                "prompt": "hi",
                "models": [
                    {"provider": "mock", "model": "m", "api_key_env": _ONE_VAR},
                    {
                        "provider": "mock",
                        "model": "m",
                        "api_key_env": _TWO_VAR,
                    },
                ],
            },
            "models": [{"provider": "mock", "model": "m"}],
        },
    ],
    ids=["discovery", "models"],
)
@pytest.mark.parametrize("trust_routes", [False, True])
def test_replay_config_refuses_candidates_that_disagree_on_api_key_env(
    result, trust_routes
):
    with pytest.raises(ValueError, match="api_key_env"):
        replay_config(result, trust_routes=trust_routes)


def test_replay_config_restores_the_api_key_env_that_matches_agree_on():
    entry = {"provider": "mock", "model": "m", "api_key_env": _OWN_VAR}
    result = _replay_result(entry)
    result["source_config"]["models"].append(dict(entry))

    assert replay_config(result)["models"][0]["api_key_env"] == _OWN_VAR


@pytest.mark.parametrize(
    "named",
    [
        {"provider": "openai", "model": "gpt-x-2026-01-01"},
        {
            "provider": "openai_compatible",
            "model": "gpt-x",
            "base_url": "https://gw.example.test/v1",
        },
    ],
    ids=["other-model", "other-provider"],
)
def test_replay_config_lends_a_discovered_model_nothing_of_a_namesake(named):
    entry = {
        **named,
        "name": "gpt-x",
        "api_key_env": _OWN_VAR,
        "supports_temperature": False,
        "adapter": "openai_chat",
        "response": "canned",
        "latency_seconds": 0.5,
        "ttft_seconds": 0.1,
    }
    result = _discovered_result({"provider": "openai", "limit": 1})
    result["source_config"]["models"] = [entry]
    result["models"][0].update(model="gpt-x", name="gpt-x")

    model = replay_config(result, {"models": [entry]})["models"][0]

    assert "api_key_env" not in model
    assert "supports_temperature" not in model
    assert "adapter" not in model
    assert "response" not in model
    assert "latency_seconds" not in model
    assert "ttft_seconds" not in model


@pytest.mark.parametrize("name", [{"name": "n"}, {}], ids=["named", "unnamed"])
def test_replay_config_keeps_the_adapter_of_an_entry_with_an_empty_provider(name):
    entry = {
        "provider": "",
        "model": "m",
        "adapter": "openai_responses",
        "api_key_env": _OWN_VAR,
        **name,
    }
    result = _replay_result(entry, {"provider": "", "model": "m", **name})

    model = replay_config(result)["models"][0]

    assert model["adapter"] == "openai_responses"
    assert model["api_key_env"] == _OWN_VAR


@pytest.mark.parametrize("name", [{"name": "n"}, {}], ids=["named", "unnamed"])
def test_replay_config_takes_the_headers_of_an_entry_with_an_empty_provider(name):
    entry = {"provider": "", "model": "m", "headers": {"X": "[REDACTED]"}, **name}
    result = _replay_result(entry, {"provider": "", "model": "m", **name})
    file_config = {"models": [{**entry, "headers": {"X": "1"}}]}

    model = replay_config(result, file_config)["models"][0]

    assert model["headers"] == {"X": "1"}


@pytest.mark.parametrize("trust_routes", [False, True])
def test_replay_config_refuses_discovery_sources_that_disagree_on_api_version(
    trust_routes,
):
    source = {"provider": "openai", "limit": 1}
    result = _discovered_result({**source, "api_version": "2026-01-01"}, source)

    with pytest.raises(ValueError, match="api_version"):
        replay_config(result, trust_routes=trust_routes)


def test_check_replay_keys_ignores_a_trailing_slash_and_wrong_typed_entries():
    entry = {
        "provider": "openai",
        "model": "m",
        "base_url": "https://gw.example.test/v1",
        "api_key_env": _OWN_VAR,
    }
    config = {"models": [{**entry, "base_url": entry["base_url"] + "/"}]}
    odd = [
        {"provider": ["openai"], "base_url": 7, "api_key_env": {"a": 1}},
        "alias",
        7,
    ]
    source = {
        "models": [*odd, entry],
        "discovery": 5,
        "environments": {"a": 3, "b": {"discovery": odd, "models": 4}},
    }

    comparison.check_replay_keys(config, source)

    with pytest.raises(ValueError, match="OWN_KEY"):
        comparison.check_replay_keys(config, {"models": odd, "aliases": 2})


def test_gemini_4_plan_bills_input_at_write_rate_from_2027_01_12(monkeypatch):
    from datetime import datetime

    from llm_preflight.plan import _request_costs
    from llm_preflight.pricing import apply_public_pricing

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 1, 12, tzinfo=tz)

    monkeypatch.setattr("llm_preflight.clock.datetime", Clock)
    model = apply_public_pricing({"provider": "gemini", "model": "gemini-4-carbon"})
    prompt = "x" * 4000

    cost, maximum = _request_costs(model, prompt, {"max_output_tokens": 100})

    assert cost == pytest.approx(1000 * 5.0 / 1e6 + 100 * 20.0 / 1e6)
    assert maximum == pytest.approx(4064 * 5.0 / 1e6 + 100 * 20.0 / 1e6)


def test_replay_keeps_each_named_entry_price():
    def ledger_entry(price):
        return {
            "provider": "openai",
            "model": "shared",
            "input_cost_per_million": price,
            "output_cost_per_million": price * 2,
            "pricing_metadata": {"source": "user override", "as_of": "2026-01-01"},
        }

    result = {
        "source_config": {"prompt": "hi", "models": []},
        "models": [
            {"provider": "openai", "model": "shared", "name": "route-a"},
            {"provider": "openai", "model": "shared", "name": "route-b"},
        ],
        "pricing_ledger": [ledger_entry(1), ledger_entry(5)],
    }

    config = replay_config(result)

    assert [m["input_cost_per_million"] for m in config["models"]] == [1, 5]


@pytest.mark.parametrize("preset", ["json", "structured", "no-reasoning"])
@pytest.mark.parametrize("provider", ["openai", "openrouter", "gemini", "anthropic"])
def test_presets_keep_options_written_directly_in_provider_options(preset, provider):
    model = {"provider": provider, "model": "test-model"}
    alone = sent_provider_options(model, expand_presets({}, [preset]))

    request = expand_presets({"provider_options": {"seed": 7}}, [preset])

    assert sent_provider_options(model, request) == {**alone, "seed": 7}
    assert expand_presets(request, [preset]) == request


def test_an_option_written_directly_wins_over_a_preset():
    request = expand_presets(
        {
            "provider_options": {
                "response_format": {"type": "json_schema"},
                "generationConfig": {"seed": 7, "responseMimeType": "text/plain"},
            }
        },
        ["structured"],
    )

    openai = sent_provider_options({"provider": "openai", "model": "m"}, request)
    assert openai["response_format"] == {"type": "json_schema"}
    gemini = sent_provider_options({"provider": "gemini", "model": "m"}, request)
    assert gemini["generationConfig"] == {
        "seed": 7,
        "responseMimeType": "text/plain",
        "thinkingConfig": {"includeThoughts": False},
    }


def test_a_preset_without_provider_options_leaves_direct_ones_as_written():
    request = expand_presets({"provider_options": {"seed": 7}}, ["low-latency"])

    assert request["provider_options"] == {"seed": 7}


@pytest.mark.parametrize(
    "top, prompt",
    [("no-reasoning", "json"), ("json", "no-reasoning"), ("low-latency", "json")],
)
def test_a_direct_option_wins_when_the_prompt_names_another_preset(top, prompt):
    schema = {"type": "json_schema"}
    config = prepare_config(
        {
            "models": [{"provider": "openai", "model": "m"}],
            "presets": [top],
            "request": {"provider_options": {"seed": 7, "response_format": schema}},
            "prompts": [{"name": "p", "prompt": "x", "presets": [prompt]}],
        }
    )
    # A config written to a file and read again must keep the same precedence.
    config = json.loads(json.dumps(config))
    profile = {**config["prompts"][0], "_custom_prompt": True}

    options = profile_request_options(config["request"], profile, config["presets"])

    sent = sent_provider_options({"provider": "openai", "model": "m"}, options)
    assert sent == {"seed": 7, "response_format": schema}


def test_a_preset_error_names_a_direct_option_as_written():
    with pytest.raises(
        ValueError, match=r"'request\.provider_options\.generationConfig'"
    ):
        expand_presets({"provider_options": {"generationConfig": None}}, ["json"])


NOTHING_COMPARED = "nothing was compared: no model is in both results"


@pytest.mark.parametrize("contracts", ["", "aa", "ab"])
def test_compare_results_without_any_model_is_not_ok(contracts):
    results = [{"models": []}, {"models": []}]
    for result, digest in zip(results, contracts, strict=False):
        result["provenance"] = {"schema_version": 1, "contract_sha256": digest}
    diff = compare_results(*results)
    assert (diff["ok"], diff["models"]) == (False, [])
    assert NOTHING_COMPARED in diff["warnings"]


@pytest.mark.parametrize(
    ("before", "after", "ok", "warned"),
    [
        ("", "n", False, True),
        ("o", "", False, True),
        ("o", "n", False, True),
        ("ko", "k", False, False),
    ],
)
def test_compare_results_warns_when_no_model_is_in_both(before, after, ok, warned):
    diff = compare_results(
        *(
            {"models": [{"name": n, "summary": _summary(1, 0.01)} for n in names]}
            for names in (before, after)
        )
    )
    assert (diff["ok"], NOTHING_COMPARED in diff["warnings"]) == (ok, warned)


@pytest.mark.parametrize("stopped", ["baseline", "current"])
def test_compare_results_fails_when_only_one_run_stopped(stopped):
    results = {
        side: {"models": [{"name": "candidate", "summary": _summary(1.0, 0.01, 1.0)}]}
        for side in ("baseline", "current")
    }
    results[stopped]["cancelled"] = True

    diff = compare_results(results["baseline"], results["current"])

    assert diff["ok"] is False
    assert (
        "a stopped run is incomplete and cannot pass a comparison" in (diff["warnings"])
    )


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"provenance": 5},
        {"provenance": {"prompts": 5}},
        {"provenance": {"prompts": [5, {}, {"sha256": []}]}},
        {"prompt_sha256": 5},
    ],
)
def test_refuse_masked_text_reads_odd_results(extra):
    config = {"prompt": "Say [REDACTED] \ud800", "prompts": [{"name": "a"}]}

    with pytest.raises(ValueError, match=r"result holds \[REDACTED\] in prompt,"):
        comparison.refuse_masked_text(config, extra)


def test_doctor_names_an_unusable_base_url():
    bad = {"provider": "openai_compatible", "model": "bad"}

    report = doctor_report(
        {"prompt": "hi", "models": [{**bad, "base_url": "https://localhost/v1"}]}
    )

    assert report["ok"] is False
    assert report["checks"][0]["message"].startswith(
        "model 'bad' has a base_url that cannot be used: "
    )


_PRESET_ROUTES = (
    "openai",
    "openai_compatible",
    "xai",
    "openrouter",
    "deepseek",
    "qwen",
    "zai",
    "moonshot",
    "minimax",
    "mistral",
    "cohere",
    "gemini",
)
_WRITTEN = {
    "response_format": {"type": "json_schema"},
    "include_reasoning": True,
    "reasoning": {"effort": "high"},
    "generationConfig": {
        "responseMimeType": "text/plain",
        "topP": 0.5,
        "thinkingConfig": {"includeThoughts": True, "thinkingBudget": 64},
    },
}


def _sent(provider, request):
    return sent_provider_options({"provider": provider, "model": "m"}, request)


@pytest.mark.parametrize("preset", ["json", "no-reasoning", "structured"])
@pytest.mark.parametrize("provider", _PRESET_ROUTES)
def test_a_value_under_all_wins_over_a_preset(provider, preset):
    request = expand_presets({"provider_options": {"all": _WRITTEN}}, [preset])

    assert _sent(provider, request) == _WRITTEN


@pytest.mark.parametrize(
    ("provider", "preset", "written", "sent"),
    [
        (
            "gemini",
            "json",
            {"generationConfig": {"topP": 0.5}},
            {
                "generationConfig": {
                    "topP": 0.5,
                    "responseMimeType": "application/json",
                }
            },
        ),
        (
            "openrouter",
            "no-reasoning",
            {"reasoning": {"effort": "low"}},
            {"reasoning": {"effort": "low"}, "include_reasoning": False},
        ),
        (
            "gemini",
            "no-reasoning",
            {"generationConfig": {"thinkingConfig": {"thinkingBudget": 0}}},
            {
                "generationConfig": {
                    "thinkingConfig": {"thinkingBudget": 0, "includeThoughts": False}
                }
            },
        ),
    ],
)
def test_a_preset_fills_around_an_object_under_all(provider, preset, written, sent):
    request = expand_presets({"provider_options": {"all": written}}, [preset])

    assert _sent(provider, request) == sent


@pytest.mark.parametrize(
    ("provider", "section", "sent"),
    [
        (
            "openai",
            {"response_format": {"type": "text"}},
            {"response_format": {"type": "text"}},
        ),
        (
            "gemini",
            {"generationConfig": {"seed": 1}},
            {"generationConfig": {"seed": 1, "responseMimeType": "application/json"}},
        ),
    ],
)
def test_a_section_value_wins_over_all_with_a_preset(provider, section, sent):
    options = {"all": _WRITTEN, provider: section}
    request = expand_presets({"provider_options": options}, ["json"])

    assert _sent(provider, request) == {**_WRITTEN, **sent}


@pytest.mark.parametrize(
    ("first", "second"), [("json", "no-reasoning"), ("no-reasoning", "json")]
)
def test_a_value_under_all_wins_when_the_prompt_names_another_preset(first, second):
    expanded = expand_presets({"provider_options": {"all": _WRITTEN}}, [first])
    expanded = json.loads(json.dumps(expanded))

    again = expand_presets(expanded, [second])

    assert all(_sent(provider, again) == _WRITTEN for provider in _PRESET_ROUTES)
    assert expand_presets(again, [first, second]) == again


def test_a_preset_leaves_unrelated_sections_as_before():
    request = expand_presets({"provider_options": {"all": {"seed": 1}}}, ["json"])

    options = request["provider_options"]
    assert options.pop("all") == {"seed": 1}
    assert options.pop("gemini") == {
        "generationConfig": {"responseMimeType": "application/json"}
    }
    assert set(options) == set(_PRESET_ROUTES) - {"gemini"}
    assert all(
        section == {"response_format": {"type": "json_object"}}
        for section in options.values()
    )


@pytest.mark.parametrize(
    ("preset", "written", "path"),
    [
        ("json", {"generationConfig": None}, "generationConfig"),
        (
            "no-reasoning",
            {"generationConfig": {"thinkingConfig": "LOW"}},
            "generationConfig.thinkingConfig",
        ),
    ],
)
def test_a_preset_error_names_the_option_under_all(preset, written, path):
    with pytest.raises(ValueError, match=rf"provider_options\.all\.{path}' must be"):
        expand_presets({"provider_options": {"all": written}}, [preset])


@pytest.mark.parametrize(
    ("metric", "old", "new"),
    [
        ("valid_output_rate", {"valid_output_rate": 1}, {"valid_output_rate": 0.5}),
        (
            "latency_p95",
            {"latency_seconds": {"p95": 0}},
            {"latency_seconds": {"p95": 0.5}},
        ),
        (
            "latency_p95",
            {"latency_seconds": {"p95": 1}},
            {"latency_seconds": {"p95": 1.5}},
        ),
        ("cost", {"estimated_cost_usd": 0}, {"estimated_cost_usd": 0.5}),
        ("cost", {"estimated_cost_usd": 1}, {"estimated_cost_usd": 1.5}),
    ],
)
def test_compare_results_accepts_a_change_exactly_at_its_threshold(metric, old, new):
    def result(changed):
        summary = {**_summary(1.0, 0.01), "valid_output_rate": 1, **changed}
        return {"models": [{"name": "model", "summary": summary}]}

    thresholds = {"valid_output_rate": -0.5, "latency_p95": 0.5, "cost": 0.5}

    diff = compare_results(result(old), result(new), thresholds)

    assert metric not in diff["models"][0]["regressions"]
