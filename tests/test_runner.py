import copy
import errno
import io
import json
import os
import stat
import sys
from pathlib import Path
from typing import ClassVar

import pytest

from llm_preflight import cli
from llm_preflight.client import (
    CohereClient,
    FoundryClient,
    MockClient,
    ProviderClient,
    create_client,
    unseen_cost_settings,
)
from llm_preflight.config import (
    custom_prompt_profile,
    load_config,
    load_prepared_config,
    run_counts,
    select_custom_prompt,
    select_test_profiles,
    validate_config_validations,
)
from llm_preflight.contracts import check_contract, provenance
from llm_preflight.decision import build_decision, result_failed
from llm_preflight.metrics import summarize as summarize_samples
from llm_preflight.plan import check_budget, estimate_budget
from llm_preflight.profiles import select_profiles
from llm_preflight.reporting import (
    _failed_tests,
    console_report,
    executive_summary,
    report,
)
from llm_preflight.runner import (
    _profile_progress_callback,
    benchmark_run_lock,
    paid_run,
    profile_requests,
    run_benchmark,
    save_result,
)


def test_benchmark_run_lock_reports_existing_run(tmp_path, monkeypatch):
    class BusyFcntl:
        LOCK_EX = 1
        LOCK_NB = 2

        @staticmethod
        def flock(_descriptor, _flags):
            raise BlockingIOError

    monkeypatch.setitem(sys.modules, "fcntl", BusyFcntl)

    with (
        pytest.raises(ValueError, match="already running"),
        benchmark_run_lock(tmp_path / "results"),
    ):
        pass


def test_result_with_a_model_that_produced_no_samples_fails_closed():
    assert result_failed({"models": [{"summary": {"requests": 0}, "samples": []}]})


def test_decision_contract_uses_pass_fail_and_inconclusive_states():
    complete = {
        "models": [
            {
                "name": "candidate",
                "summary": {"requests": 1, "failed": 0, "valid_output_rate": 1},
                "samples": [{"valid_output": True}],
            }
        ],
        "cost_confidence": "complete",
        "pricing_coverage": {"models": []},
        "source_config_path": "/workspace/benchmark.json",
    }
    failed = {
        **complete,
        "models": [
            {
                "name": "candidate",
                "summary": {"requests": 1, "failed": 1, "valid_output_rate": 0},
                "samples": [{"valid_output": False}],
            }
        ],
    }
    degraded = {
        **complete,
        "cost_confidence": "partial",
        "pricing_coverage": {
            "models": [
                {
                    "provider": "openai_compatible",
                    "model": "unpriced",
                    "status": "unknown",
                }
            ]
        },
        "models": [
            {
                **complete["models"][0],
                "summary": {
                    "requests": 1,
                    "failed": 0,
                    "valid_output_rate": 1,
                },
            }
        ],
    }

    assert build_decision(complete) == {
        "schema_version": 1,
        "state": "pass",
        "reason_code": "benchmark_passed",
        "reason": "All requested models passed with complete, uninterrupted evidence.",
        "safe_next_command": "llm-preflight /workspace/benchmark.json --doctor --json",
        "blocking_warnings": [],
    }
    failed_with_degraded_evidence = {**degraded, "models": failed["models"]}
    assert build_decision(failed_with_degraded_evidence)["state"] == "fail"
    assert build_decision(failed_with_degraded_evidence)["blocking_warnings"] == [
        "Pricing is unknown for openai_compatible:unpriced; resolve its pricing before using this result.",
        "Cost confidence is partial; complete cost evidence is required.",
    ]
    api_failure = build_decision(failed)
    assert api_failure["reason_code"] == "api_failure"
    assert api_failure["safe_next_command"] == (
        "llm-preflight /workspace/benchmark.json --doctor --json"
    )
    contract_failure = build_decision(
        {
            **complete,
            "models": [
                {
                    "name": "candidate",
                    "summary": {"requests": 1, "failed": 0, "valid_output_rate": 0},
                    "samples": [{"valid_output": False}],
                }
            ],
        }
    )
    assert contract_failure["reason_code"] == "contract_failure"
    assert contract_failure["safe_next_command"] == (
        "llm-preflight /workspace/benchmark.json --dry-run --json"
    )
    assert build_decision(degraded) == {
        "schema_version": 1,
        "state": "inconclusive",
        "reason_code": "degraded_evidence",
        "reason": "Evidence is degraded; resolve blocking warnings before using this result.",
        "safe_next_command": "llm-preflight /workspace/benchmark.json --doctor --json",
        "blocking_warnings": [
            "Pricing is unknown for openai_compatible:unpriced; resolve its pricing before using this result.",
            "Cost confidence is partial; complete cost evidence is required.",
        ],
    }
    unsafe_identifier = {
        **degraded,
        "pricing_coverage": {
            "models": [
                {
                    "provider": "provider\nname",
                    "model": "m" * 200,
                    "status": "stale",
                }
            ]
        },
    }
    warning = build_decision(unsafe_identifier)["blocking_warnings"][0]
    assert "\n" not in warning
    assert "provider?name" in warning
    assert "m" * 121 not in warning


def test_run_benchmark_requires_current_pricing_before_making_requests():
    with pytest.raises(ValueError, match="pricing coverage is incomplete"):
        run_benchmark(
            {
                "prompt": "Reply with ok.",
                "models": [{"provider": "openai_compatible", "model": "local"}],
                "require_current_pricing": True,
            }
        )


def test_run_benchmark_allows_mock_models_when_current_pricing_is_required():
    result = run_benchmark(
        {
            "prompt": "Reply with ok.",
            "models": [{"provider": "mock", "model": "local", "response": "ok"}],
            "require_current_pricing": True,
            "warmups": 0,
            "repetitions": 1,
        }
    )

    assert result["pricing_coverage"]["models"][0]["pricing_exempt"] is True
    assert result["decision"]["state"] == "inconclusive"
    assert result["decision"]["schema_version"] == 1
    assert result["decision"]["blocking_warnings"] == [
        "Mock-only runs do not provide live-provider evidence."
    ]


def test_current_pricing_gate_names_undated_prices_in_its_remedy():
    with pytest.raises(ValueError, match="unknown, undated, or stale"):
        run_benchmark(
            {
                "prompt": "Reply with ok.",
                "models": [
                    {
                        "provider": "openai_compatible",
                        "model": "local",
                        "input_cost_per_million": 1,
                        "output_cost_per_million": 2,
                        "pricing_metadata": {"source": "user override"},
                    }
                ],
                "require_current_pricing": True,
            }
        )


def test_benchmark_records_the_source_config_path_without_putting_it_in_config():
    result = run_benchmark(
        {
            "prompt": "Reply with ok.",
            "models": [{"provider": "mock", "model": "local", "response": "ok"}],
            "warmups": 0,
            "repetitions": 1,
            "_source_config_path": "/workspace/benchmark.json",
        }
    )

    assert result["source_config_path"] == "/workspace/benchmark.json"
    assert result["schema_version"] == 1
    assert "_source_config_path" not in result["source_config"]
    assert result["pricing_ledger"][0]["source"] == "unknown"
    assert len(result["pricing_fingerprint"]) == 64
    assert result["pricing_coverage"]["summary"]["exempt"] == 1
    assert result["pricing_coverage"]["models"][0]["pricing_exempt"] is True


def test_source_config_leaves_out_a_presets_limit_without_changing_the_input():
    from llm_preflight.config import apply_provider_presets

    config = apply_provider_presets(
        {
            "prompt": "Reply with ok.",
            "presets": ["low-latency"],
            "models": [{"provider": "mock", "model": "local", "response": "ok"}],
            "warmups": 0,
            "repetitions": 1,
        }
    )
    before = copy.deepcopy(config)

    result = run_benchmark(config)

    assert "max_output_tokens" not in result["source_config"]["request"]
    assert result["settings"]["request"]["max_output_tokens"] == 256
    assert config == before


def test_budget_and_result_share_the_tiered_cached_pricing_ledger(monkeypatch):
    class CachedUsageClient:
        def __init__(self, model):
            self.model = {"base_url": "https://mock.local", **model}

        def run(self, _prompt, _request):
            return {
                "ok": True,
                "latency_seconds": 0.001,
                "ttft_seconds": 0.001,
                "output_tokens_per_second": 10_000,
                "input_tokens": 200_001,
                "cached_input_tokens": 3,
                "output_tokens": 10,
                "response_chars": 2,
                "response": "ok",
                "error": None,
            }

    config = {
        "prompt": "x" * 800_004,
        "models": [{"provider": "gemini", "model": "gemini-3.1-pro-preview"}],
        "repetitions": 1,
        "warmups": 0,
        "request": {"max_output_tokens": 10},
    }
    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda model, _timeout: CachedUsageClient(model),
    )

    budget = estimate_budget(config)
    result = run_benchmark(config)

    assert budget["estimated_cost_usd"] == pytest.approx(0.800184)
    assert result["models"][0]["summary"]["estimated_cost_usd"] == pytest.approx(
        0.8001732
    )
    assert budget["pricing_ledger"] == result["pricing_ledger"]
    assert budget["pricing_fingerprint"] == result["pricing_fingerprint"]
    assert budget["pricing_ledger"][0]["pricing_tiers"][1] == {
        "input_cost_per_million": 4.0,
        "output_cost_per_million": 18.0,
        "cached_input_cost_per_million": 0.4,
    }


def test_load_config_accepts_named_prompts_without_legacy_prompt(tmp_path):
    path = tmp_path / "benchmark.json"
    path.write_text(
        '{"prompts":[{"name":"csv-review","prompt":"Review this CSV"}],'
        '"models":[{"model":"fake"}]}'
    )

    assert load_config(path)["prompts"][0]["name"] == "csv-review"


def test_config_rejects_empty_contains_and_builtin_prompt_name_collisions():
    with pytest.raises(ValueError, match="contains must be a non-empty string"):
        validate_config_validations({"validation": {"contains": ""}})

    with pytest.raises(ValueError, match="collide with built-in"):
        validate_config_validations(
            {"prompts": [{"name": "quick-migration-check", "prompt": "hello"}]}
        )

    with pytest.raises(ValueError, match="collide with built-in"):
        validate_config_validations(
            {"prompts": [{"name": "reasoning", "prompt": "hello"}]}
        )


def test_load_config_accepts_model_alias_strings(tmp_path):
    path = tmp_path / "benchmark.json"
    path.write_text(
        '{"prompt":"hi","aliases":{"fast":{"model":"fake"}},"models":["fast"]}'
    )

    assert load_config(path)["models"] == ["fast"]


def test_load_config_resolves_prompt_file_relative_to_config(tmp_path):
    data_dir = tmp_path / "fixtures"
    data_dir.mkdir()
    (data_dir / "orders.csv").write_text("order_id,total\nA-1,20\nA-2,-5")
    path = tmp_path / "benchmark.json"
    path.write_text(
        '{"prompts":[{"name":"csv-review","prompt_file":"fixtures/orders.csv"}],'
        '"models":[{"model":"fake"}]}'
    )

    config = load_config(path)

    assert config["prompts"][0]["prompt"] == "order_id,total\nA-1,20\nA-2,-5"


def test_load_config_rejects_prompt_file_path_traversal(tmp_path):
    path = tmp_path / "benchmark.json"
    path.write_text(
        '{"prompts":[{"name":"csv-review","prompt_file":"../orders.csv"}],'
        '"models":[{"model":"fake"}]}'
    )

    with pytest.raises(ValueError, match="must stay within the config directory"):
        load_config(path)


def test_load_config_prepares_a_confined_png_input_without_storing_its_bytes(tmp_path):
    image_dir = tmp_path / "fixtures"
    image_dir.mkdir()
    image = image_dir / "receipt.png"
    image.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + (3).to_bytes(4, "big")
        + (2).to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
    )
    path = tmp_path / "benchmark.json"
    path.write_text(
        '{"prompt":"Read the receipt.","request":{"input_images":['
        '{"path":"fixtures/receipt.png","mime_type":"image/png"}]},'
        '"models":[{"model":"fake"}]}'
    )

    image_input = load_config(path)["request"]["input_images"][0]

    assert image_input["path"] == "fixtures/receipt.png"
    assert image_input["mime_type"] == "image/png"
    assert image_input["width"] == 3
    assert image_input["height"] == 2
    assert len(image_input["sha256"]) == 64
    assert "data" not in image_input


def test_load_config_rejects_image_input_outside_the_config_directory(tmp_path):
    path = tmp_path / "benchmark.json"
    path.write_text(
        '{"prompt":"Read this.","request":{"input_images":['
        '{"path":"../receipt.png","mime_type":"image/png"}]},'
        '"models":[{"model":"fake"}]}'
    )

    with pytest.raises(ValueError, match="must stay within the config directory"):
        load_config(path)


def test_load_config_rejects_an_image_mime_type_that_disagrees_with_its_header(
    tmp_path,
):
    image = tmp_path / "receipt.png"
    image.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + (1).to_bytes(4, "big")
        + (1).to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
    )
    path = tmp_path / "benchmark.json"
    path.write_text(
        '{"prompt":"Read this.","request":{"input_images":['
        '{"path":"receipt.png","mime_type":"image/jpeg"}]},'
        '"models":[{"model":"fake"}]}'
    )

    with pytest.raises(ValueError, match="must match the file content"):
        load_config(path)


def test_image_input_results_retain_only_configured_metadata(tmp_path):
    image = tmp_path / "receipt.png"
    image.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + (1).to_bytes(4, "big")
        + (1).to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
    )
    path = tmp_path / "benchmark.json"
    path.write_text(
        '{"prompt":"Read this.","request":{"input_images":['
        '{"path":"receipt.png","mime_type":"image/png"}]},'
        '"repetitions":1,"warmups":0,'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )

    result = run_benchmark(load_config(path))
    image_input = result["source_config"]["request"]["input_images"][0]

    assert image_input["path"] == "receipt.png"
    assert len(image_input["sha256"]) == 64
    assert "data" not in image_input
    assert "_config_dir" not in result["source_config"]
    assert "_image_base_dir" not in result["settings"]["request"]


def test_load_config_accepts_data_url_inputs_without_retaining_image_bytes(tmp_path):
    path = tmp_path / "benchmark.json"
    path.write_text(
        '{"prompt":"Read this.","request":{"input_images":['
        '{"data_url":"data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="}]},'
        '"models":[{"model":"fake"}]}'
    )

    image_input = load_config(path)["request"]["input_images"][0]

    assert image_input["source"] == "data_url"
    assert image_input["mime_type"] == "image/gif"
    assert "data_url" not in image_input
    assert image_input["_data_base64"]

    config = load_config(path)
    config["models"] = [{"provider": "mock", "model": "local", "response": "ok"}]
    config["repetitions"] = 1
    config["warmups"] = 0
    result = run_benchmark(config)

    retained = result["source_config"]["request"]["input_images"][0]
    assert retained["source"] == "data_url"
    assert "_data_base64" not in retained
    assert "data_url" not in retained


def test_mock_provider_reads_verified_image_inputs(tmp_path):
    image = tmp_path / "receipt.png"
    image.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + (1).to_bytes(4, "big")
        + (1).to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
    )
    path = tmp_path / "benchmark.json"
    path.write_text(
        '{"prompt":"Read this.","request":{"input_images":['
        '{"path":"receipt.png","mime_type":"image/png"}]},'
        '"repetitions":1,"warmups":0,'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )
    config = load_config(path)
    image.write_bytes(image.read_bytes() + b"changed")

    result = run_benchmark(config)

    assert result["models"][0]["samples"][0]["ok"] is False


def test_select_custom_prompt_keeps_top_level_temperature_and_both_preset_sets():
    from llm_preflight.config import apply_provider_presets

    config = apply_provider_presets(
        {
            "presets": ["json"],
            "request": {"temperature": 0.2},
            "prompts": [
                {
                    "name": "review",
                    "prompt": "Review",
                    "presets": ["no-reasoning"],
                    "request": {"max_output_tokens": 50},
                }
            ],
            "models": [{"model": "fake"}],
        }
    )

    request = select_custom_prompt(config, "review")["request"]

    assert request["temperature"] == 0.2
    assert request["max_output_tokens"] == 50
    assert request["provider_options"]["openai"]["response_format"] == {
        "type": "json_object"
    }
    assert request["provider_options"]["openrouter"]["include_reasoning"] is False


def test_prompt_provider_options_keep_top_level_preset_defaults_for_the_gate(
    tmp_path, monkeypatch
):
    """A prompt provider_options object must not drop top-level preset defaults.

    The gate fingerprints the request after select_custom_prompt. The run must
    send that same request, including preset defaults the prompt did not set.
    """
    captured = []

    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            captured.append(dict(options))
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 1,
                "output_tokens": 1,
                "response_chars": 2,
                "response": "ok",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    config = {
        "name": "wipe",
        "presets": ["json"],
        "request": {"temperature": 0.2},
        "prompts": [
            {
                "name": "review",
                "prompt": "Review",
                "request": {
                    "provider_options": {"openrouter": {"models": ["only-this"]}}
                },
            }
        ],
        "models": [{"provider": "openai", "model": "gpt-4.1-mini"}],
        "repetitions": 1,
        "warmups": 0,
    }
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config))
    from llm_preflight.attestation import current_fingerprints
    from llm_preflight.config import apply_provider_presets
    from llm_preflight.contracts import request_fingerprint

    prepared = select_custom_prompt(apply_provider_presets(load_config(path)), "review")
    result = run_benchmark(prepared)
    sent = captured[0]
    fingerprint = request_fingerprint(sent)
    current = current_fingerprints(path, {"prompt": "review"})

    assert sent["temperature"] == 0.2
    assert sent["provider_options"]["openai"]["response_format"] == {
        "type": "json_object"
    }
    assert sent["provider_options"]["openrouter"]["models"] == ["only-this"]
    assert result["provenance"]["prompts"][0]["request_sha256"] == fingerprint
    assert current["prompts"][0]["request_sha256"] == fingerprint


def test_test_provider_options_keep_top_level_preset_defaults_for_the_gate(
    tmp_path, monkeypatch
):
    """A --tests provider_options object must not drop top-level preset defaults.

    The gate fingerprints that profile request. The run must send it, including
    preset defaults the test left unset.
    """
    captured = []

    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            captured.append(dict(options))
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 1,
                "output_tokens": 1,
                "response_chars": 2,
                "response": "ok",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    config = {
        "name": "wipe",
        "presets": ["json"],
        "request": {"temperature": 0.2},
        "prompts": [
            {
                "name": "review",
                "prompt": "Review",
                "request": {
                    "provider_options": {"openrouter": {"models": ["only-this"]}}
                },
            }
        ],
        "models": [{"provider": "openai", "model": "gpt-4.1-mini"}],
        "repetitions": 1,
        "warmups": 0,
    }
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config))
    from llm_preflight.attestation import current_fingerprints
    from llm_preflight.config import apply_provider_presets
    from llm_preflight.contracts import request_fingerprint

    prepared = apply_provider_presets(load_config(path))
    result = run_benchmark(prepared, "review")
    sent = captured[0]
    fingerprint = request_fingerprint(sent)
    current = current_fingerprints(path, {"tests": "review"})

    assert sent["temperature"] == 0.2
    assert sent["provider_options"]["openai"]["response_format"] == {
        "type": "json_object"
    }
    assert sent["provider_options"]["openrouter"]["models"] == ["only-this"]
    assert result["provenance"]["prompts"][0]["request_sha256"] == fingerprint
    assert current["prompts"][0]["request_sha256"] == fingerprint


def test_a_prompt_preset_does_not_overwrite_an_explicit_parent_temperature(
    tmp_path, monkeypatch
):
    """A prompt preset fills only unset keys. It must not replace a temperature
    the parent request already set, under --prompt or under --tests."""
    captured = []

    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            captured.append(dict(options))
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 1,
                "output_tokens": 1,
                "response_chars": 2,
                "response": "ok",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    config = {
        "name": "wipe",
        "presets": ["json"],
        "request": {"temperature": 0.9},
        "prompts": [
            {
                "name": "review",
                "prompt": "Review",
                "presets": ["low-latency"],
                "request": {
                    "provider_options": {"openrouter": {"models": ["only-this"]}}
                },
            }
        ],
        "models": [{"provider": "openai", "model": "gpt-4.1-mini"}],
        "repetitions": 1,
        "warmups": 0,
    }
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config))
    from llm_preflight.attestation import current_fingerprints
    from llm_preflight.config import apply_provider_presets
    from llm_preflight.contracts import request_fingerprint

    loaded = load_config(path)
    prompt_run = run_benchmark(
        select_custom_prompt(apply_provider_presets(loaded), "review")
    )
    prompt_sent = captured[0]
    captured.clear()
    tests_run = run_benchmark(apply_provider_presets(load_config(path)), "review")
    tests_sent = captured[0]

    for sent in (prompt_sent, tests_sent):
        assert sent["temperature"] == 0.9
        assert sent["max_output_tokens"] == 256
        assert sent["provider_options"]["openai"]["response_format"] == {
            "type": "json_object"
        }
        assert sent["provider_options"]["openrouter"]["models"] == ["only-this"]
    assert request_fingerprint(prompt_sent) == request_fingerprint(tests_sent)
    fingerprint = request_fingerprint(tests_sent)
    assert prompt_run["provenance"]["prompts"][0]["request_sha256"] == fingerprint
    assert tests_run["provenance"]["prompts"][0]["request_sha256"] == fingerprint
    assert (
        current_fingerprints(path, {"prompt": "review"})["prompts"][0]["request_sha256"]
        == fingerprint
    )
    assert (
        current_fingerprints(path, {"tests": "review"})["prompts"][0]["request_sha256"]
        == fingerprint
    )


def test_a_builtin_test_applies_its_own_presets_over_the_parent_request(
    tmp_path, monkeypatch
):
    """A built-in test runs the same every time: its presets and request
    replace the parent request, as before 2.22.0. A custom prompt in the same
    run keeps the explicit parent temperature. Dry-run, run and gate agree."""
    captured = []

    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            captured.append((prompt, dict(options)))
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 1,
                "output_tokens": 1,
                "response_chars": 2,
                "response": "ok",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    parent = {
        "temperature": 0.7,
        "max_output_tokens": 4000,
        "provider_options": {
            "openrouter": {"reasoning": {"enabled": True, "effort": "high"}}
        },
    }
    config = {
        "name": "builtin",
        "request": parent,
        "prompts": [{"name": "review", "prompt": "Review", "presets": ["json"]}],
        "models": [{"provider": "openai", "model": "gpt-4.1-mini"}],
        "suite_repetitions": 1,
        "warmups": 0,
    }
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config))
    from llm_preflight.attestation import current_fingerprints
    from llm_preflight.config import apply_provider_presets
    from llm_preflight.contracts import request_fingerprint
    from llm_preflight.plan import budget_work
    from llm_preflight.presets import expand_presets

    selector = "strict-json-extraction,review"
    prepared = apply_provider_presets(load_config(path))
    result = run_benchmark(prepared, selector)
    builtin = next(options for prompt, options in captured if prompt != "Review")
    custom = next(options for prompt, options in captured if prompt == "Review")

    # v2.21.2: the test's presets expand into its own request, which then
    # replaces the parent keys, so the parent provider_options do not survive.
    assert builtin == {
        **parent,
        **expand_presets({}, ["structured"]),
        "system_prompt": "Return only valid JSON with no Markdown formatting.",
    }
    assert builtin["temperature"] == 0
    assert builtin["max_output_tokens"] == 256
    assert builtin["provider_options"]["openrouter"]["reasoning"] == {"enabled": False}
    assert custom["temperature"] == 0.7
    assert custom["max_output_tokens"] == 4000
    assert custom["provider_options"]["openrouter"]["reasoning"]["enabled"] is True
    sent = {request_fingerprint(options) for _, options in captured}
    recorded = {entry["request_sha256"] for entry in result["provenance"]["prompts"]}
    gated = {
        entry["request_sha256"]
        for entry in current_fingerprints(path, {"tests": selector})["prompts"]
    }
    budgeted = {
        request_fingerprint(options)
        for _, options in budget_work({**prepared, "profiles": selector}, [])
    }
    assert sent == recorded == gated == budgeted
    assert len(sent) == 2


def test_a_library_run_with_presets_and_no_request_sends_what_the_cli_sends(
    tmp_path, monkeypatch
):
    """Top-level presets without a request expand onto an empty request, as the
    CLI, MCP server and gate do, so a direct run_benchmark caller sends no
    temperature and records the hash the gate computes. Without presets, the
    default request still applies."""
    captured = []

    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            captured.append(dict(options))
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 1,
                "output_tokens": 1,
                "response_chars": 2,
                "response": "ok",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    config = {
        "name": "defaults",
        "prompt": "hi",
        "presets": ["json"],
        "models": [{"provider": "openai", "model": "gpt-4.1-mini"}],
        "repetitions": 1,
        "warmups": 0,
    }
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config))
    from llm_preflight.attestation import current_fingerprints
    from llm_preflight.config import apply_provider_presets
    from llm_preflight.contracts import request_fingerprint

    direct = run_benchmark(load_config(path))
    direct_sent = captured[0]
    captured.clear()
    prepared = run_benchmark(apply_provider_presets(load_config(path)))
    prepared_sent = captured[0]

    from llm_preflight.presets import expand_presets

    # The CLI, MCP and gate shape is unchanged from 2.22.0.
    assert apply_provider_presets(load_config(path))["request"] == expand_presets(
        {}, ["json"]
    )
    assert "temperature" not in direct_sent
    assert "max_output_tokens" not in direct_sent
    assert prepared_sent == direct_sent
    fingerprint = request_fingerprint(direct_sent)
    assert direct["provenance"]["prompts"][0]["request_sha256"] == fingerprint
    assert prepared["provenance"]["prompts"][0]["request_sha256"] == fingerprint
    assert current_fingerprints(path)["prompts"][0]["request_sha256"] == fingerprint
    captured.clear()
    run_benchmark({k: v for k, v in config.items() if k != "presets"})
    assert captured[0]["temperature"] == 0
    assert captured[0]["max_output_tokens"] == 256


def test_run_benchmark_expands_top_level_presets_into_the_request(monkeypatch):
    captured = []

    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            captured.append(dict(options))
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 1,
                "output_tokens": 1,
                "response_chars": 2,
                "response": "ok",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )

    result = run_benchmark(
        {
            "prompt": "hi",
            "presets": ["low-latency"],
            "request": {"temperature": 0.2},
            "models": [{"provider": "openai", "model": "fake"}],
            "repetitions": 1,
            "warmups": 0,
        }
    )

    assert captured[0]["temperature"] == 0.2
    assert captured[0]["max_output_tokens"] == 256
    assert result["settings"]["request"]["max_output_tokens"] == 256
    from llm_preflight.contracts import request_fingerprint

    assert result["provenance"]["prompts"][0]["request_sha256"] == request_fingerprint(
        captured[0]
    )


def test_select_custom_prompt_applies_named_request_and_validation():
    config = {
        "prompts": [
            {
                "name": "csv-review",
                "prompt": "Review this CSV",
                "system_prompt": "Return JSON.",
                "request": {"temperature": 0, "max_output_tokens": 500},
                "validation": {"contains": "rows"},
            }
        ],
        "models": [{"model": "fake"}],
    }

    selected = select_custom_prompt(config, "csv-review")

    assert selected["prompt_name"] == "csv-review"
    assert selected["prompt"] == "Review this CSV"
    assert selected["request"]["system_prompt"] == "Return JSON."
    assert selected["request"]["max_output_tokens"] == 500
    assert selected["validation"] == {"contains": "rows"}


def test_custom_prompt_profile_converts_validation_to_single_case():
    profile = custom_prompt_profile(
        {
            "name": "source-to-quiz",
            "prompt": "Return JSON",
            "system_prompt": "Only JSON.",
            "request": {"max_output_tokens": 500},
            "validation": {"regex": '"questions"\\s*:\\s*\\['},
        }
    )

    assert profile["name"] == "source-to-quiz"
    assert profile["request"] == {"max_output_tokens": 500}
    assert profile["system_prompt"] == "Only JSON."
    assert profile["cases"] == [
        {
            "id": "source-to-quiz",
            "prompt": "Return JSON",
            "evaluator": {"type": "regex", "regex": '"questions"\\s*:\\s*\\['},
        }
    ]


def test_custom_prompt_profile_preserves_fenced_json_policy():
    profile = custom_prompt_profile(
        {
            "name": "parser-aligned-contract",
            "prompt": "Return JSON",
            "validation": {
                "json_schema": {"required": ["exclude"]},
                "allow_fenced_json": True,
            },
        }
    )

    assert profile["cases"][0]["evaluator"] == {
        "type": "json_schema",
        "schema": {"required": ["exclude"]},
        "allow_fenced_json": True,
    }


def test_validation_rejects_fenced_json_policy_without_a_json_validator():
    with pytest.raises(ValueError, match="allow_fenced_json requires a JSON validator"):
        validate_config_validations({"validation": {"allow_fenced_json": True}})


def test_custom_prompt_profile_combines_common_validators():
    profile = custom_prompt_profile(
        {
            "name": "contract",
            "prompt": "Return a short JSON object.",
            "validation": {
                "json_object": True,
                "no_markdown": True,
                "max_chars": 40,
            },
        }
    )

    assert profile["cases"][0]["evaluator"] == {
        "type": "all",
        "evaluators": [
            {"type": "json_object"},
            {"type": "no_markdown"},
            {"type": "max_chars", "maximum": 40},
        ],
    }


@pytest.mark.parametrize(
    ("validation", "message"),
    [
        ({"json_object": "yes"}, "json_object must be a boolean"),
        ({"exact_count": -1}, "exact_count must be a non-negative integer"),
        ({"exact_count": 2}, "exact_count requires json_array"),
        ({"allowed_values": []}, "allowed_values must be a non-empty list"),
        ({"numeric_tolerance": 1}, "numeric_tolerance requires numeric_answer"),
        ({"max_chars": 1.5}, "max_chars must be a non-negative integer"),
    ],
)
def test_common_validator_configuration_is_checked(validation, message):
    with pytest.raises(ValueError, match=message):
        validate_config_validations({"validation": validation})


def test_report_handles_missing_usage():
    result = {
        "benchmark": "test",
        "run_id": "abc",
        "timestamp": "2026-01-01T00:00:00Z",
        "prompt_sha256": "1234567890abcdef",
        "prompt_name": "csv-review",
        "models": [
            {
                "name": "model-a",
                "summary": {
                    "success_rate": 1,
                    "latency_seconds": {"p50": 1, "p95": 2},
                    "ttft_seconds": {"p50": None},
                    "output_tokens_per_second": {"p50": None},
                    "estimated_cost_usd": None,
                },
            }
        ],
    }
    rendered = report(result)
    assert "Prompt: **csv-review** (`1234567890ab`)" in rendered
    assert "| model-a | 100% | 1.000s | 2.000s | n/a | n/a | n/a |" in rendered


def test_plain_prompt_validation_failure_cannot_pass_or_be_recommended():
    result = run_benchmark(
        {
            "name": "plain-validation",
            "prompt": "Reply with ok.",
            "validation": {"contains": "required"},
            "models": [
                {
                    "name": "invalid-but-fast",
                    "provider": "mock",
                    "model": "local",
                    "response": "wrong",
                    "input_cost_per_million": 1,
                    "output_cost_per_million": 1,
                }
            ],
            "repetitions": 1,
            "warmups": 0,
        }
    )

    summary = result["models"][0]["summary"]
    assert summary["valid_output_rate"] == 0
    rendered = console_report(result)
    assert "invalid-but-fast" in rendered
    assert "FAIL" in rendered
    assert "| invalid-but-fast | FAIL | config prompt |" in report(result)
    assert "Recommended: unavailable; mock results are local test data." in rendered
    assert (
        "Excluded from recommendations: **invalid-but-fast** (failed: config prompt)."
        in report(result)
    )


def test_consumer_parser_reports_raw_json_contract_only_failure():
    result = run_benchmark(
        {
            "models": [
                {
                    "provider": "mock",
                    "model": "local",
                    "response": 'Explanation\n```json\n{"route":"billing"}\n```',
                }
            ],
            "warmups": 0,
            "suite_repetitions": 1,
            "prompts": [
                {
                    "name": "routing",
                    "prompt": "Route this request.",
                    "validation": {
                        "consumer": "fenced_ok",
                        "json_schema": {
                            "type": "object",
                            "required": ["route"],
                        },
                    },
                }
            ],
        },
        profile_selector="routing",
    )

    sample = result["models"][0]["profiles"][0]["samples"][0]
    assert sample["valid_output"] is False
    assert sample["consumer_valid_output"] is True
    assert sample["contract_only_failure"] is True
    assert result["models"][0]["profiles"][0]["summary"]["contract_only_failures"] == 1
    assert "contract-only failure" in report(result)


def test_profile_consumer_rejection_is_in_human_contract_diagnostics():
    result = run_benchmark(
        {
            "models": [
                {"provider": "mock", "model": "local", "response": "```json\n{}\n```"}
            ],
            "warmups": 0,
            "suite_repetitions": 1,
            "prompts": [
                {
                    "name": "profile",
                    "prompt": "JSON",
                    "validation": {
                        "consumer": "raw_json",
                        "json_object": True,
                        "allow_fenced_json": True,
                    },
                }
            ],
        },
        profile_selector="profile",
    )

    assert "consumer rejection(s)" in report(result)
    assert "consumer rejection(s)" in console_report(result)


def test_consumer_rejection_fails_a_benchmark_that_is_more_permissive_than_production():
    result = run_benchmark(
        {
            "prompt": "Return JSON.",
            "validation": {
                "consumer": "raw_json",
                "json_object": True,
                "allow_fenced_json": True,
            },
            "models": [
                {"provider": "mock", "model": "local", "response": "```json\n{}\n```"}
            ],
            "warmups": 0,
            "repetitions": 1,
        }
    )

    sample = result["models"][0]["samples"][0]
    assert sample["valid_output"] is False
    assert sample["consumer_valid_output"] is False
    assert result["models"][0]["summary"]["consumer_rejections"] == 1
    assert result_failed(result) is True
    assert "consumer rejection(s)" in report(result)
    assert "consumer rejection(s)" in console_report(result)


def test_golden_answer_reports_accuracy_and_expected_observed_confusion():
    result = run_benchmark(
        {
            "models": [
                {"provider": "mock", "model": "right", "response": "billing"},
                {"provider": "mock", "model": "wrong", "response": "account"},
            ],
            "warmups": 0,
            "suite_repetitions": 1,
            "prompts": [
                {
                    "name": "route-golden",
                    "prompt": "Route this request.",
                    "validation": {"golden": "billing"},
                }
            ],
        },
        profile_selector="route-golden",
    )

    right = result["models"][0]["profiles"][0]["summary"]
    wrong = result["models"][1]["profiles"][0]["summary"]
    assert right["golden_accuracy"] == 1
    assert wrong["golden_accuracy"] == 0
    assert wrong["golden_confusion"] == [
        {"expected": "billing", "observed": "account", "count": 1}
    ]


def test_golden_accuracy_is_independent_of_other_contracts_and_normalizes_confusion():
    result = run_benchmark(
        {
            "models": [{"provider": "mock", "model": "local", "response": "BILLING"}],
            "warmups": 0,
            "suite_repetitions": 1,
            "prompts": [
                {
                    "name": "golden",
                    "prompt": "Route",
                    "validation": {"golden": "billing", "max_chars": 3},
                }
            ],
        },
        profile_selector="golden",
    )

    summary = result["models"][0]["profiles"][0]["summary"]
    assert summary["golden_accuracy"] == 1
    assert summary["golden_confusion"] == [
        {"expected": "billing", "observed": "billing", "count": 1}
    ]


def test_transport_error_is_excluded_from_golden_evidence():
    result = run_benchmark(
        {
            "models": [{"provider": "invalid", "model": "broken"}],
            "warmups": 0,
            "suite_repetitions": 1,
            "prompts": [
                {
                    "name": "golden",
                    "prompt": "Route",
                    "validation": {"golden": "billing"},
                }
            ],
        },
        profile_selector="golden",
    )

    summary = result["models"][0]["profiles"][0]["summary"]
    assert summary["golden_accuracy"] is None
    assert summary["golden_confusion"] == []


def test_deep_json_run_saves_an_invalid_output_artifact(tmp_path):
    result = run_benchmark(
        {
            "prompt": "Return JSON.",
            "validation": {"json_array": True},
            "models": [
                {
                    "provider": "mock",
                    "model": "local",
                    "response": "[" * 2_000 + "0" + "]" * 2_000,
                }
            ],
            "warmups": 0,
            "repetitions": 1,
        }
    )

    assert result["models"][0]["samples"][0]["evaluation_error"] == "invalid JSON"
    assert save_result(result, tmp_path).exists()


def test_plain_prompt_supports_exact_validation_and_rejects_unknown_rules():
    result = run_benchmark(
        {
            "prompt": "Reply with ok.",
            "validation": {"exact": "ok"},
            "models": [{"provider": "mock", "model": "local", "response": "not ok"}],
            "repetitions": 1,
            "warmups": 0,
        }
    )
    assert result["models"][0]["samples"][0]["valid_output"] is False

    with pytest.raises(ValueError, match="unknown validation keys: expected"):
        run_benchmark(
            {
                "prompt": "Reply with ok.",
                "validation": {"expected": "ok"},
                "models": [{"provider": "mock", "model": "local"}],
            }
        )


def test_unexpected_per_model_request_exception_is_saved_as_api_failure(monkeypatch):
    class Client:
        model: ClassVar = {"base_url": "https://example.test"}

        def __init__(self, fail):
            self.fail = fail

        def run(self, _prompt, _options):
            if self.fail:
                raise ValueError("host could not be resolved")
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 1,
                "input_tokens": 1,
                "output_tokens": 1,
                "response_chars": 2,
                "response": "ok",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda model, _timeout: Client(model["model"] == "broken"),
    )
    result = run_benchmark(
        {
            "prompt": "Reply with ok.",
            "models": [
                {"provider": "openai", "model": "working"},
                {"provider": "openai", "model": "broken"},
            ],
            "repetitions": 1,
            "warmups": 0,
        }
    )

    assert [model["summary"]["failed"] for model in result["models"]] == [0, 1]
    assert result["models"][1]["samples"][0]["failure_category"] == "network"


def test_run_benchmark_rejects_jev_before_any_provider_request(monkeypatch):
    called = []
    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda *args, **kwargs: (
            called.append(args)
            or (_ for _ in ()).throw(AssertionError("create_client must not run"))
        ),
    )

    with pytest.raises(ValueError, match=r"text smoke adapter|incompatible"):
        run_benchmark(
            {
                "prompt": "Reply with ok.",
                "models": [
                    {
                        "provider": "mock",
                        "model": "local",
                        "response": "ok",
                    },
                    {
                        "provider": "openrouter",
                        "model": "typesafe/jev-latest",
                        "catalog_type": "decision",
                    },
                ],
                "repetitions": 1,
                "warmups": 0,
            }
        )

    assert called == []


def test_incompatible_catalog_failure_is_not_an_api_failure():
    decision = build_decision(
        {
            "source_config_path": "/workspace/benchmark.json",
            "models": [
                {
                    "name": "jev",
                    "summary": {"requests": 1, "failed": 1, "valid_output_rate": 0},
                    "samples": [
                        {
                            "ok": False,
                            "failure_category": "incompatible_catalog_type",
                            "error": "typed-decision model",
                        }
                    ],
                }
            ],
        }
    )

    assert decision["state"] == "fail"
    assert decision["reason_code"] == "incompatible_catalog_type"
    assert decision["safe_next_command"] == (
        "llm-preflight /workspace/benchmark.json --doctor --json"
    )


def test_profile_run_groups_quality_and_operational_metrics(monkeypatch):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            response = "billing"
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 10,
                "input_tokens": 5,
                "output_tokens": 1,
                "response_chars": len(response),
                "response": response,
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    result = run_benchmark(
        {
            "name": "profiles",
            "prompt": "legacy-required-prompt",
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "suite_repetitions": 1,
        },
        profile_selector="classification",
    )
    profile = result["models"][0]["profiles"][0]
    assert profile["name"] == "exact-routing-check"
    assert profile["summary"]["quality_score"] == 1 / 3
    assert profile["summary"]["valid_output_rate"] == 1 / 3
    assert len(profile["samples"]) == 3
    rendered = report(result)
    assert "| fake | exact-routing-check | 33% | 100% |" in rendered


def _observed_run(monkeypatch, reported, profile_selector=None):
    """Run one route whose requests report these models, warmup first."""
    answers = iter(reported)

    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            observed = next(answers)
            return {
                "ok": observed != "fail",
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 10,
                "input_tokens": 5,
                "output_tokens": 1,
                "response_chars": 7,
                "response": "billing",
                "observed_model": None if observed == "fail" else observed,
                "error": "HTTP 500" if observed == "fail" else None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    return run_benchmark(
        {
            "name": "observed",
            "prompt": "Route the ticket.",
            "models": [{"provider": "openai", "model": "gpt-4.1-mini"}],
            "repetitions": len(reported) - 1,
            "warmups": 1,
            "suite_repetitions": 1,
        },
        profile_selector=profile_selector,
    )


@pytest.mark.parametrize(
    ("reported", "observed"),
    [
        (["gpt-4.1-mini-2025-04-14"] * 3, "gpt-4.1-mini-2025-04-14"),
        (
            ["gpt-4.1-mini-b", None, ["gpt-4.1-mini-a", "gpt-4.1-mini-b"]],
            ["gpt-4.1-mini-a", "gpt-4.1-mini-b"],
        ),
        (["gpt-4.1-mini-a", None, None], "gpt-4.1-mini-a"),
        ([None, None, "fail"], None),
    ],
    ids=["agreeing", "disagreeing", "warmup-only", "none-reported"],
)
def test_run_records_each_route_observed_model_from_every_response(
    monkeypatch, reported, observed
):
    result = _observed_run(monkeypatch, reported)

    assert result["models"][0]["observed_model"] == observed
    assert [sample["observed_model"] for sample in result["models"][0]["samples"]]


def test_profile_run_records_the_observed_model_of_its_profile_requests(monkeypatch):
    result = _observed_run(
        monkeypatch,
        ["gpt-4.1-mini-a"] + ["gpt-4.1-mini-a"] * 3,
        profile_selector="classification",
    )

    assert result["models"][0]["observed_model"] == "gpt-4.1-mini-a"


def test_observed_model_changes_no_provenance_fingerprint(monkeypatch):
    first = _observed_run(monkeypatch, ["gpt-4.1-mini-a"] * 3)
    second = _observed_run(monkeypatch, ["gpt-4.1-mini-b"] * 3)

    assert first["models"][0]["observed_model"] == "gpt-4.1-mini-a"
    assert second["models"][0]["observed_model"] == "gpt-4.1-mini-b"
    assert first["provenance"] == second["provenance"]


def test_run_benchmark_reports_live_model_and_request_progress(monkeypatch):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": 2,
                "response": "ok",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    events = []

    run_benchmark(
        {
            "prompt": "test",
            "models": [
                {
                    "provider": "openai",
                    "model": "fake",
                    "input_cost_per_million": 1,
                    "output_cost_per_million": 2,
                }
            ],
            "warmups": 1,
            "repetitions": 2,
        },
        progress=events.append,
    )

    assert events[0] == {
        "type": "model_start",
        "model_index": 1,
        "model_total": 1,
        "provider": "openai",
        "model": "fake",
        "request_total": 2,
    }
    completed = [event for event in events if event["type"] == "request_complete"]
    assert [event["request_index"] for event in completed] == [1, 2]
    assert completed[0]["status"] == "ok"
    assert completed[0]["input_tokens"] == 10
    assert completed[0]["output_tokens"] == 2
    assert completed[0]["estimated_cost_usd"] == 0.000014
    assert events[-1]["type"] == "model_complete"
    assert events[-1]["input_tokens"] == 20
    assert events[-1]["output_tokens"] == 4
    assert events[-1]["estimated_cost_usd"] == pytest.approx(0.000028)
    result = run_benchmark(
        {
            "prompt": "test",
            "models": [
                {
                    "provider": "openai",
                    "model": "fake",
                    "input_cost_per_million": 1,
                    "output_cost_per_million": 2,
                }
            ],
            "warmups": 1,
            "repetitions": 2,
        }
    )
    assert result["models"][0]["warmup_summary"]["requests"] == 1
    assert result["total_estimated_cost_usd"] == pytest.approx(0.000042)


def test_benchmark_reports_partial_cost_and_unpriced_models():
    result = run_benchmark(
        {
            "prompt": "test",
            "models": [
                {
                    "name": "priced",
                    "provider": "mock",
                    "model": "priced-model",
                    "input_cost_per_million": 1,
                    "output_cost_per_million": 2,
                },
                {
                    "name": "unpriced",
                    "provider": "mock",
                    "model": "unpriced-model",
                },
            ],
            "warmups": 0,
            "repetitions": 1,
        }
    )

    assert result["schema_version"] == 1
    assert result["total_estimated_cost_usd"] is None
    assert result["priced_cost_usd"] == pytest.approx(0.000003)
    assert result["cost_confidence"] == "partial"
    assert result["unpriced_models"] == [
        {"name": "unpriced", "provider": "mock", "model": "unpriced-model"}
    ]
    assert (
        "- Estimated cost: unavailable; one or more models lack pricing. Known cost subtotal: "
        "**$0.000003** including warmups."
    ) in report(result)


def _unpriced_mock_result():
    return run_benchmark(
        {
            "prompt": "test",
            "models": [{"provider": "mock", "model": "unpriced"}],
            "warmups": 1,
            "repetitions": 1,
        }
    )


def test_cost_reason_names_one_hour_writes_counted_in_a_warmup_summary():
    result = _unpriced_mock_result()
    result["models"][0]["warmup_summary"]["cost_coverage"][
        "unpriced_one_hour_requests"
    ] = 1

    assert "unavailable; 1h cache writes cannot be priced at the bundled" in report(
        result
    )


def test_cost_reason_ignores_one_hour_writes_that_an_owner_rate_prices():
    result = _unpriced_mock_result()
    result["models"][0]["samples"][0]["cache_write_1h"] = True

    assert "unavailable; one or more models lack pricing" in report(result)


def test_wholly_unpriced_run_with_no_warmups_has_unknown_cost_confidence():
    result = run_benchmark(
        {
            "prompt": "test",
            "models": [{"provider": "mock", "model": "unpriced"}],
            "warmups": 0,
            "repetitions": 1,
        }
    )

    assert result["total_estimated_cost_usd"] is None
    assert result["priced_cost_usd"] is None
    assert result["cost_confidence"] == "unknown"


@pytest.mark.parametrize(
    ("usage", "warmups", "failed", "confidence", "subtotal"),
    [
        ([None], 0, False, "unknown", None),
        ([20, None], 0, False, "partial", 0.00014),
        ([None, 20], 1, False, "partial", 0.00014),
        ([None], 0, True, "unknown", None),
        ([0], 0, False, "complete", 0.0),
    ],
)
def test_benchmark_cost_evidence_includes_every_request(
    monkeypatch, usage, warmups, failed, confidence, subtotal
):
    from llm_preflight.reporting import render_job_summary, render_report_html

    responses = iter(usage)

    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            count = next(responses)
            return {
                "ok": not failed,
                "error": "request failed" if failed else None,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "input_tokens": 0 if count == 0 else 100,
                "output_tokens": count,
                "response": "billing",
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    events = []
    result = run_benchmark(
        {
            "prompt": "I was charged twice",
            "warmups": warmups,
            "repetitions": len(usage) - warmups,
            "concurrency": 1,
            "models": [
                {
                    "provider": "openai",
                    "model": "test-model",
                    "input_cost_per_million": 1,
                    "output_cost_per_million": 2,
                }
            ],
        },
        progress=events.append,
    )

    assert result["cost_confidence"] == confidence
    assert (
        result["priced_cost_usd"] == pytest.approx(subtotal)
        if subtotal is not None
        else result["priced_cost_usd"] is None
    )
    assert result["total_estimated_cost_usd"] == (
        0 if confidence == "complete" else None
    )
    assert result["unpriced_models"] == []
    assert result["cost_coverage"] == {
        "known_requests": sum(value is not None for value in usage),
        "missing_usage_requests": usage.count(None),
        "missing_price_requests": 0,
        "unobserved_retry_requests": 0,
    }
    assert result["decision"]["state"] == (
        "fail" if failed else "pass" if confidence == "complete" else "inconclusive"
    )
    if confidence != "complete":
        assert "usage" in " ".join(result["decision"]["blocking_warnings"]).lower()
        assert "missing usage" in report(result)
        assert "- Recommended: unavailable" in report(result)
        assert "Estimated cost: n/a" in render_job_summary(result)
        assert "estimated cost: n/a" in render_report_html(result)
        assert "output tokens" in render_job_summary(result)
        assert "n/a output tokens" in render_job_summary(result)
        if subtotal is not None:
            assert "Known cost subtotal: $0.000140" in render_job_summary(result)
    for event in events:
        if event.get("type") == "request_complete" and event["output_tokens"] is None:
            assert event["estimated_cost_usd"] is None


def test_profile_progress_reports_invalid_outputs_separately(monkeypatch):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": 5,
                "response": "wrong",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    events = []

    run_benchmark(
        {
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "suite_repetitions": 1,
        },
        profile_selector="classification",
        progress=events.append,
    )

    completed = [event for event in events if event["type"] == "request_complete"]
    assert completed[0]["status"] == "ok"
    assert completed[0]["valid_output"] is False
    assert completed[0]["evaluation_error"] == "exact match failed"
    assert events[-1]["type"] == "model_complete"
    assert events[-1]["failed"] == 0
    assert events[-1]["invalid_outputs"] == 3


def test_load_profile_progress_includes_concurrency_level(monkeypatch):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": 9,
                "response": "benchmark",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    events = []

    run_benchmark(
        {
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "suite_repetitions": 1,
        },
        profile_selector="load",
        progress=events.append,
    )

    phases = [event["phase"] for event in events if event["type"] == "request_complete"]
    assert "concurrency-health-check/load-short@c1" in phases
    assert "concurrency-health-check/load-short@c5" in phases
    assert "concurrency-health-check/load-short@c10" in phases


def test_run_benchmark_can_select_profiles_from_config(monkeypatch):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": 2,
                "response": "ok",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    result = run_benchmark(
        {
            "prompt": "test",
            "profiles": "classification",
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "suite_repetitions": 1,
        }
    )
    profile_names = [profile["name"] for profile in result["models"][0]["profiles"]]
    assert profile_names == ["exact-routing-check"]
    assert result["settings"]["profiles"] == ["exact-routing-check"]


def test_run_benchmark_can_mix_builtin_and_custom_prompt_profiles(monkeypatch):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            response = '{"questions":[]}' if "quiz" in prompt else "billing"
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": len(response),
                "response": response,
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    result = run_benchmark(
        {
            "prompts": [
                {
                    "name": "source-to-quiz",
                    "prompt": "make quiz",
                    "validation": {"regex": '"questions"\\s*:\\s*\\['},
                }
            ],
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "suite_repetitions": 1,
        },
        profile_selector="classification,source-to-quiz",
    )

    profiles = result["models"][0]["profiles"]
    assert [profile["name"] for profile in profiles] == [
        "exact-routing-check",
        "source-to-quiz",
    ]
    assert profiles[1]["summary"]["quality_score"] == 1
    assert result["settings"]["profiles"] == [
        "exact-routing-check",
        "source-to-quiz",
    ]


def test_custom_prompt_profile_presets_expand_into_request_options(monkeypatch):
    captured_options = []

    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            captured_options.append(dict(options))
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": 16,
                "response": '{"questions":[]}',
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )

    run_benchmark(
        {
            "models": [{"provider": "gemini", "model": "fake"}],
            "warmups": 0,
            "suite_repetitions": 1,
            "prompts": [
                {
                    "name": "source-to-quiz",
                    "prompt": "Make a quiz",
                    "presets": ["structured"],
                    "request": {"max_output_tokens": 1200},
                    "validation": {"contains": "questions"},
                }
            ],
        },
        profile_selector="source-to-quiz",
    )

    assert captured_options[0]["max_output_tokens"] == 1200
    assert captured_options[0]["provider_options"]["gemini"]["generationConfig"] == {
        "responseMimeType": "application/json",
        "thinkingConfig": {"includeThoughts": False},
    }


def test_profile_runs_can_save_only_failed_responses(monkeypatch):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def __init__(self):
            self.calls = 0

        def run(self, prompt, options):
            self.calls += 1
            response = "wrong" if self.calls == 1 else "billing"
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": len(response),
                "response": response,
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )

    result = run_benchmark(
        {
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "suite_repetitions": 2,
            "save_responses": "failures",
            "prompts": [
                {
                    "name": "custom-check",
                    "prompt": "Return billing",
                    "validation": {"contains": "billing"},
                }
            ],
        },
        profile_selector="custom-check",
    )

    samples = result["models"][0]["profiles"][0]["samples"]
    failed, passed = sorted(samples, key=lambda sample: sample["valid_output"])
    assert failed["response"] == "wrong"
    assert "response" not in passed


def test_run_benchmark_records_failure_reasons_and_can_save_only_failures(monkeypatch):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def __init__(self):
            self.calls = 0

        def run(self, prompt, options):
            self.calls += 1
            response = "bad" if self.calls == 1 else "expected"
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": len(response),
                "response": response,
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    result = run_benchmark(
        {
            "prompt": "test",
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "repetitions": 2,
            "save_responses": "failures",
            "validation": {"contains": "expected"},
        }
    )
    model = result["models"][0]
    assert model["summary"]["failed"] == 0
    assert model["summary"]["failure_reasons"] == {}
    failed, passed = sorted(model["samples"], key=lambda sample: sample["valid_output"])
    assert failed["valid_output"] is False
    assert failed["evaluation_error"] == "response did not contain 'expected'"
    assert failed["response"] == "bad"
    assert "response" not in passed
    assert result["source_config"]["save_responses"] == "failures"


def test_run_benchmark_stop_on_any_fail_stops_after_failed_model(monkeypatch):
    class FakeClient:
        def __init__(self, model):
            self.model = {"base_url": "https://example.test", **model}

        def run(self, prompt, options):
            response = "bad" if self.model["model"] == "bad-model" else "expected"
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": len(response),
                "response": response,
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient(model)
    )

    result = run_benchmark(
        {
            "prompt": "test",
            "models": [
                {"provider": "openai", "model": "bad-model"},
                {"provider": "openai", "model": "good-model"},
            ],
            "warmups": 0,
            "repetitions": 1,
            "validation": {"contains": "expected"},
            "stop_on": "any-fail",
        }
    )

    assert [model["model"] for model in result["models"]] == ["bad-model"]
    assert result["models"][0]["summary"]["failed"] == 0
    assert result["models"][0]["samples"][0]["valid_output"] is False


def test_run_benchmark_stop_on_api_error_ignores_test_failures(monkeypatch):
    class FakeClient:
        def __init__(self, model):
            self.model = {"base_url": "https://example.test", **model}

        def run(self, prompt, options):
            response = "wrong" if self.model["model"] == "weak-model" else "expected"
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": len(response),
                "response": response,
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient(model)
    )

    result = run_benchmark(
        {
            "prompt": "test",
            "models": [
                {"provider": "openai", "model": "weak-model"},
                {"provider": "openai", "model": "good-model"},
            ],
            "warmups": 0,
            "repetitions": 1,
            "validation": {"contains": "expected"},
            "stop_on": "api-error",
        }
    )

    assert [model["model"] for model in result["models"]] == [
        "weak-model",
        "good-model",
    ]
    assert result["models"][0]["summary"]["failed"] == 0
    assert result["models"][0]["samples"][0]["valid_output"] is False


def test_run_benchmark_stop_on_test_fail_stops_on_invalid_output(monkeypatch):
    class FakeClient:
        def __init__(self, model):
            self.model = {"base_url": "https://example.test", **model}

        def run(self, prompt, options):
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": 5,
                "response": "wrong",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient(model)
    )

    result = run_benchmark(
        {
            "prompt": "test",
            "models": [
                {"provider": "openai", "model": "weak-model"},
                {"provider": "openai", "model": "good-model"},
            ],
            "warmups": 0,
            "repetitions": 1,
            "validation": {"contains": "expected"},
            "stop_on": "test-fail",
        }
    )

    assert [model["model"] for model in result["models"]] == ["weak-model"]


def test_failed_validation_keeps_response_preview_without_full_response(monkeypatch):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            response = "I cannot produce that shape."
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": len(response),
                "response": response,
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )

    result = run_benchmark(
        {
            "prompt": "test",
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "repetitions": 1,
            "validation": {"contains": "questions"},
        }
    )

    sample = result["models"][0]["samples"][0]
    assert sample["ok"] is True
    assert sample["valid_output"] is False
    assert sample["response_preview"] == "I cannot produce that shape."
    assert "response" not in sample


def test_failed_profile_validation_keeps_response_preview(monkeypatch):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            response = "wrong"
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": len(response),
                "response": response,
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )

    result = run_benchmark(
        {
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "suite_repetitions": 1,
        },
        profile_selector="classification",
    )

    sample = result["models"][0]["profiles"][0]["samples"][0]
    assert sample["ok"] is True
    assert sample["valid_output"] is False
    assert sample["response_preview"] == "wrong"
    assert "response" not in sample


def test_validation_failure_summary_hints_use_real_pipeline_samples(
    monkeypatch, tmp_path
):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            response = "```json\n{}\n```"
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 5,
                "response_chars": len(response),
                "response": response,
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )

    result = run_benchmark(
        {
            "prompt": "Return JSON",
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "repetitions": 1,
            "save_responses": "failures",
            "validation": {
                "json_schema": {"type": "object", "required": ["questions"]}
            },
        }
    )

    assert result["models"][0]["summary"]["failure_hints"] == [
        "response appears to be fenced Markdown instead of raw output"
    ]
    sample = result["models"][0]["samples"][0]
    assert sample["json_parsing_policy"] == "raw_json"
    assert sample["response_preview"] == "```json {} ```"
    assert sample["response"] == "```json\n{}\n```"
    artifact = json.loads(save_result(result, tmp_path).read_text())
    saved_sample = artifact["models"][0]["samples"][0]
    assert saved_sample["json_parsing_policy"] == "raw_json"
    assert saved_sample["response"] == "```json\n{}\n```"


def test_custom_fenced_json_contract_keeps_successful_output_out_of_artifacts(
    monkeypatch,
):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            response = '```json\n{"exclude":[2,3,4]}\n```'
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 5,
                "response_chars": len(response),
                "response": response,
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )

    result = run_benchmark(
        {
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "suite_repetitions": 1,
            "prompts": [
                {
                    "name": "exclude-contract",
                    "prompt": "Return JSON",
                    "validation": {
                        "json_schema": {
                            "type": "object",
                            "required": ["exclude"],
                        },
                        "allow_fenced_json": True,
                    },
                }
            ],
        },
        profile_selector="exclude-contract",
    )

    sample = result["models"][0]["profiles"][0]["samples"][0]
    assert sample["valid_output"] is True
    assert sample["json_parsing_policy"] == "single_fenced_block"
    assert "response" not in sample


def test_profile_validation_failure_summary_hints_use_real_pipeline_samples(
    monkeypatch,
):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            response = "Note: I must output only JSON."
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 5,
                "response_chars": len(response),
                "response": response,
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )

    result = run_benchmark(
        {
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "suite_repetitions": 1,
            "prompts": [
                {
                    "name": "source-to-quiz",
                    "prompt": "Make quiz",
                    "validation": {"regex": '"questions"\\s*:\\s*\\['},
                }
            ],
        },
        profile_selector="source-to-quiz",
    )

    assert result["models"][0]["profiles"][0]["summary"]["failure_hints"] == [
        "reasoning or commentary appeared before the expected answer"
    ]


def test_report_ends_with_executive_summary_categories():
    def summary(latency, cost, success=1):
        return {
            "requests": 2,
            "successful": round(2 * success),
            "failed": 2 - round(2 * success),
            "success_rate": success,
            "latency_seconds": {"mean": latency, "p50": latency, "p95": latency},
            "ttft_seconds": {"p50": latency},
            "output_tokens_per_second": {"p50": 10},
            "input_tokens": 10,
            "output_tokens": 5,
            "estimated_cost_usd": cost,
        }

    result = {
        "cost_confidence": "complete",
        "benchmark": "ranked",
        "run_id": "abc",
        "timestamp": "2026-01-01T00:00:00Z",
        "prompt_sha256": "1234567890abcdef",
        "total_estimated_cost_usd": 0.0045,
        "models": [
            {"name": "balanced", "summary": summary(1.5, 0.001)},
            {"name": "fast", "summary": summary(1, 0.003)},
            {"name": "cheap-unreliable", "summary": summary(3, 0.0005, 0.5)},
        ],
    }

    rendered = report(result)
    assert "## Executive summary" in rendered
    assert "- Fastest: **fast** — 1.000s mean latency." in rendered
    assert "- Cheapest: **balanced** — $0.001000 estimated total." in rendered
    assert "- Best value: **balanced**" in rendered
    assert (
        "- Recommended: **balanced** — passed every selected test and led the "
        "qualified value ranking."
    ) in rendered
    assert (
        "- Excluded from recommendations: **cheap-unreliable** (failed: config prompt)."
    ) in rendered
    assert "- Estimated cost: **$0.004500** including warmups." in rendered
    assert rendered.rstrip().endswith(
        "Value equally weights reliability, relative speed, and relative cost "
        "among models that passed every selected test."
    )


def test_executive_summary_excludes_models_that_fail_any_selected_profile():
    def summary(latency, cost, reliability):
        return {
            "requests": 3,
            "successful": 3,
            "failed": 0,
            "success_rate": 1,
            "valid_output_rate": reliability,
            "quality_score": reliability,
            "latency_seconds": {"mean": latency, "p50": latency, "p95": latency},
            "ttft_seconds": {"p50": latency},
            "output_tokens_per_second": {"p50": 10},
            "input_tokens": 10,
            "output_tokens": 5,
            "estimated_cost_usd": cost,
        }

    result = {
        "cost_confidence": "complete",
        "benchmark": "profile-gate",
        "run_id": "abc",
        "timestamp": "2026-01-01T00:00:00Z",
        "prompt_sha256": "1234567890abcdef",
        "models": [
            {
                "name": "fast-cheap-but-failed",
                "profiles": [
                    {"name": "chat-fast", "summary": summary(0.5, 0.00001, 1)},
                    {
                        "name": "structured-extraction",
                        "summary": summary(0.5, 0.00001, 2 / 3),
                    },
                ],
            },
            {
                "name": "qualified",
                "profiles": [
                    {"name": "chat-fast", "summary": summary(1, 0.0001, 1)},
                    {
                        "name": "structured-extraction",
                        "summary": summary(1, 0.0001, 1),
                    },
                ],
            },
        ],
    }

    rendered = report(result)

    assert "- Fastest: **qualified** — 1.000s mean latency." in rendered
    assert "- Cheapest: **qualified** — $0.000200 estimated total." in rendered
    assert "- Best value: **qualified**" in rendered
    assert (
        "- Excluded from recommendations: **fast-cheap-but-failed** "
        "(failed: structured-extraction)."
    ) in rendered


def test_report_includes_pricing_warnings():
    result = {
        "benchmark": "pricing",
        "run_id": "abc",
        "timestamp": "2026-01-01T00:00:00Z",
        "prompt_sha256": "1234567890abcdef",
        "pricing_warnings": [
            {
                "provider": "openai_compatible",
                "model": "local",
                "message": "pricing is unknown",
            }
        ],
        "pricing_coverage": {
            "summary": {"selected": 1, "priced": 0, "stale": 0, "unknown": 1},
            "models": [
                {
                    "provider": "openai_compatible",
                    "model": "local",
                    "status": "unknown",
                    "source": "unknown",
                    "as_of": None,
                    "remediation": "add a reviewed direct-provider price override or update the official snapshot",
                }
            ],
        },
        "models": [
            {
                "name": "local",
                "summary": {
                    "requests": 1,
                    "successful": 1,
                    "failed": 0,
                    "success_rate": 1,
                    "latency_seconds": {"mean": 1, "p50": 1, "p95": 1},
                    "ttft_seconds": {"p50": 0.5},
                    "output_tokens_per_second": {"p50": 10},
                    "estimated_cost_usd": None,
                },
            }
        ],
    }

    rendered = report(result)

    assert "## Pricing warnings" in rendered
    assert "openai_compatible/local: pricing is unknown" in rendered
    assert "## Pricing coverage" in rendered
    assert "add a reviewed direct-provider price override" in rendered


def test_zero_reliability_model_cannot_rank_as_cheapest():
    result = {
        "cost_confidence": "complete",
        "benchmark": "failed-cheap",
        "run_id": "abc",
        "timestamp": "2026-01-01T00:00:00Z",
        "prompt_sha256": "1234567890abcdef",
        "models": [
            {
                "name": "failed",
                "summary": {
                    "requests": 1,
                    "successful": 0,
                    "failed": 1,
                    "success_rate": 0,
                    "latency_seconds": {"mean": None, "p50": None, "p95": None},
                    "ttft_seconds": {"p50": None},
                    "output_tokens_per_second": {"p50": None},
                    "estimated_cost_usd": 0,
                },
            },
            {
                "name": "working",
                "summary": {
                    "requests": 1,
                    "successful": 1,
                    "failed": 0,
                    "success_rate": 1,
                    "latency_seconds": {"mean": 1, "p50": 1, "p95": 1},
                    "ttft_seconds": {"p50": 0.5},
                    "output_tokens_per_second": {"p50": 10},
                    "estimated_cost_usd": 0.001,
                },
            },
        ],
    }
    rendered = report(result)
    assert "- Cheapest: **working** — $0.001000 estimated total." in rendered


def test_low_reliability_model_cannot_rank_as_best_value():
    def summary(latency, cost, reliability):
        return {
            "requests": 3,
            "successful": 3,
            "failed": 0,
            "success_rate": 1,
            "valid_output_rate": reliability,
            "latency_seconds": {"mean": latency, "p50": latency, "p95": latency},
            "ttft_seconds": {"p50": latency},
            "output_tokens_per_second": {"p50": 10},
            "input_tokens": 10,
            "output_tokens": 5,
            "estimated_cost_usd": cost,
        }

    result = {
        "cost_confidence": "complete",
        "benchmark": "ranked",
        "run_id": "abc",
        "timestamp": "2026-01-01T00:00:00Z",
        "prompt_sha256": "1234567890abcdef",
        "models": [
            {"name": "reliable", "summary": summary(2, 0.01, 1)},
            {"name": "cheap-weak", "summary": summary(1, 0.0001, 0.33)},
        ],
    }

    rendered = report(result)

    assert "- Best value: **reliable**" in rendered
    assert "- Best value: **cheap-weak**" not in rendered


def test_console_report_uses_aligned_terminal_table_and_optional_color():
    result = {
        "benchmark": "console",
        "run_id": "abc",
        "timestamp": "2026-01-01T00:00:00Z",
        "prompt_sha256": "1234567890abcdef",
        "models": [
            {
                "name": "model-a",
                "summary": {
                    "requests": 1,
                    "successful": 1,
                    "failed": 0,
                    "success_rate": 1,
                    "latency_seconds": {"mean": 1, "p50": 1, "p95": 1},
                    "ttft_seconds": {"p50": 0.5},
                    "output_tokens_per_second": {"p50": 10},
                    "input_tokens": 5,
                    "output_tokens": 2,
                    "estimated_cost_usd": 0.0001,
                },
            }
        ],
    }

    plain = console_report(result)
    assert "┌" in plain and "│ Model" in plain
    assert "| Model |" not in plain
    assert "\x1b[" not in plain
    assert "=== EXECUTIVE SUMMARY ===" in plain
    assert "\x1b[" in console_report(result, color=True)


def test_console_report_visually_separates_results_quality_and_decision():
    result = {
        "benchmark": "console",
        "run_id": "abc",
        "timestamp": "2026-01-01T00:00:00Z",
        "prompt_sha256": "1234567890abcdef",
        "models": [],
        "pricing_coverage": {
            "models": [{"provider": "provider", "model": "model", "status": "unknown"}]
        },
        "cost_confidence": "unknown",
    }

    rendered = console_report(result, color=True)

    assert "=== RESULTS ===" in rendered
    assert "=== QUALITY GATE ===" in rendered
    assert "=== DECISION ===" in rendered
    assert "Decision: inconclusive (exit 3)" in rendered
    assert (
        "Pricing is unknown for provider:model; resolve its pricing before using this result."
        in rendered
    )
    assert "=== EXECUTIVE SUMMARY ===" in rendered
    assert rendered.index("=== DECISION ===") < rendered.index(
        "=== EXECUTIVE SUMMARY ==="
    )


def test_console_report_includes_pass_fail_dashboard():
    result = {
        "benchmark": "smoke",
        "run_id": "run-1",
        "timestamp": "2026-07-12T00:00:00+00:00",
        "prompt_sha256": "abc123",
        "models": [
            {
                "name": "passing",
                "summary": {
                    "requests": 1,
                    "successful": 1,
                    "failed": 0,
                    "success_rate": 1,
                    "latency_seconds": {"mean": 1, "p50": 1, "p95": 1},
                    "ttft_seconds": {"p50": 0.2},
                    "output_tokens_per_second": {"p50": 10},
                    "estimated_cost_usd": 0.001,
                },
            },
            {
                "name": "failing",
                "summary": {
                    "requests": 1,
                    "successful": 0,
                    "failed": 1,
                    "success_rate": 0,
                    "latency_seconds": {"mean": None, "p50": None, "p95": None},
                    "ttft_seconds": {"p50": None},
                    "output_tokens_per_second": {"p50": None},
                    "estimated_cost_usd": 0.001,
                    "failure_reasons": {"rate limited": 1},
                },
            },
        ],
    }

    rendered = console_report(result)

    assert "Pass/fail dashboard" in rendered
    assert "passing" in rendered
    assert "PASS" in rendered
    assert "failing" in rendered
    assert "FAIL" in rendered
    assert "rate limited" in rendered


def test_console_report_compacts_http_failure_details_in_quality_gate():
    result = {
        "benchmark": "smoke",
        "run_id": "run-1",
        "timestamp": "2026-08-14T00:00:00+00:00",
        "prompt_sha256": "abc123",
        "models": [
            {
                "name": "failing",
                "summary": {
                    "requests": 1,
                    "successful": 0,
                    "failed": 1,
                    "success_rate": 0,
                    "latency_seconds": {"mean": None, "p50": None, "p95": None},
                    "ttft_seconds": {"p50": None},
                    "output_tokens_per_second": {"p50": None},
                    "estimated_cost_usd": None,
                    "failure_reasons": {
                        'HTTP 400: {"request_id":"req_123", "error": "temperature is deprecated for this model"}': 1
                    },
                },
            }
        ],
    }

    rendered = console_report(result)

    assert "HTTP 400 request failed" in rendered
    assert "req_123" not in rendered
    assert "temperature is deprecated" not in rendered


def test_save_result_also_writes_markdown_report(tmp_path):
    result = {
        "benchmark": "saved",
        "run_id": "abc12345",
        "timestamp": "2026-01-01T00:00:00+00:00",
        "prompt_sha256": "1234567890abcdef",
        "models": [],
    }
    output_dir = tmp_path / "results"
    json_path = save_result(result, output_dir)
    markdown_path = json_path.with_suffix(".md")
    assert json_path.exists()
    assert markdown_path.exists()
    assert markdown_path.read_text().startswith("# saved\n")
    assert stat.S_IMODE(json_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(markdown_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(output_dir.stat().st_mode) == 0o700


def _saved_result():
    return {
        "benchmark": "saved",
        "run_id": "abc12345",
        "timestamp": "2026-01-01T00:00:00+00:00",
        "prompt_sha256": "1234567890abcdef",
        "models": [],
    }


def _fail_writing(monkeypatch, number):
    """Make the `number`th file opened by descriptor fail part way through."""
    opened = []
    real = os.fdopen

    def fdopen(descriptor, *args, **kwargs):
        file = real(descriptor, *args, **kwargs)
        opened.append(1)
        if len(opened) == number:
            write = file.write

            def partial(content):
                write(content[:10])
                file.flush()
                raise OSError(errno.ENOSPC, "No space left on device")

            file.write = partial
        return file

    monkeypatch.setattr(os, "fdopen", fdopen)


@pytest.mark.parametrize(
    ("number", "kept"),
    [(1, []), (2, [".json"]), (3, [".json", ".md"])],
    ids=["json", "md", "summary"],
)
def test_save_result_removes_a_file_it_could_not_finish(
    tmp_path, monkeypatch, number, kept
):
    whole = save_result(_saved_result(), tmp_path / "whole")
    _fail_writing(monkeypatch, number)

    with pytest.raises(OSError, match="No space left"):
        save_result(_saved_result(), tmp_path / "results")

    left = sorted((tmp_path / "results").iterdir())
    assert [path.name for path in left] == [
        whole.with_suffix(suffix).name for suffix in kept
    ]
    for path in left:
        assert path.read_bytes() == (whole.parent / path.name).read_bytes()


@pytest.mark.parametrize("suffix", [".json", ".md"])
def test_save_result_never_replaces_or_removes_an_existing_file(tmp_path, suffix):
    name = save_result(_saved_result(), tmp_path / "first").with_suffix(suffix).name
    existing = tmp_path / "results" / name
    existing.parent.mkdir()
    existing.write_text("mine")

    with pytest.raises(FileExistsError):
        save_result(_saved_result(), existing.parent)

    assert existing.read_text() == "mine"


def test_save_result_redacts_secret_values_from_artifacts(tmp_path):
    result = {
        "benchmark": "saved",
        "run_id": "abc12345",
        "timestamp": "2026-01-01T00:00:00+00:00",
        "prompt_sha256": "1234567890abcdef",
        "models": [
            {
                "name": "private",
                "summary": {
                    "requests": 1,
                    "successful": 0,
                    "failed": 1,
                    "success_rate": 0,
                    "latency_seconds": {"mean": None, "p50": None, "p95": None},
                    "ttft_seconds": {"p50": None},
                    "output_tokens_per_second": {"p50": None},
                    "estimated_cost_usd": 0.001,
                    "failure_reasons": {
                        "Authorization Bearer saved-redaction-secret": 1
                    },
                },
            }
        ],
        "source_config": {
            "models": [
                {
                    "model": "private",
                    "headers": {"Authorization": "Bearer saved-redaction-secret"},
                }
            ],
            "api_token": "saved-redaction-secret",
        },
    }
    output_dir = tmp_path / "results"

    json_path = save_result(result, output_dir)

    for path in [
        json_path,
        json_path.with_suffix(".md"),
        json_path.with_suffix(".summary.md"),
    ]:
        assert "saved-redaction-secret" not in path.read_text()


def test_save_responses_true_keeps_every_plain_prompt_response(monkeypatch):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": 2,
                "response": "ok",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )

    result = run_benchmark(
        {
            "prompt": "test",
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "repetitions": 1,
            "save_responses": True,
        }
    )

    assert result["models"][0]["samples"][0]["response"] == "ok"


def test_save_responses_unrecognized_value_drops_the_response(monkeypatch):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": 2,
                "response": "ok",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )

    result = run_benchmark(
        {
            "prompt": "test",
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "repetitions": 1,
            "save_responses": "always",
        }
    )

    assert "response" not in result["models"][0]["samples"][0]


def test_fail_fast_stops_on_first_failed_model_without_explicit_stop_on(monkeypatch):
    class FakeClient:
        def __init__(self, model):
            self.model = {"base_url": "https://example.test", **model}

        def run(self, prompt, options):
            response = "bad" if self.model["model"] == "bad-model" else "expected"
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": len(response),
                "response": response,
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient(model)
    )

    result = run_benchmark(
        {
            "prompt": "test",
            "models": [
                {"provider": "openai", "model": "bad-model"},
                {"provider": "openai", "model": "good-model"},
            ],
            "warmups": 0,
            "repetitions": 1,
            "validation": {"contains": "expected"},
            "fail_fast": True,
        }
    )

    assert [model["model"] for model in result["models"]] == ["bad-model"]


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ('{"models":[{"model":"fake"}]}', "requires 'prompt' or 'prompts'"),
        (
            '{"prompts":"nope","models":[{"model":"fake"}]}',
            "'prompts' must be a list",
        ),
        (
            '{"prompts":["not-an-object"],"models":[{"model":"fake"}]}',
            r"prompts\[0\]' must be an object",
        ),
        (
            '{"prompts":[{"prompt":"hi"}],"models":[{"model":"fake"}]}',
            r"prompts\[0\] requires 'name'",
        ),
        (
            (
                '{"prompts":[{"name":"x","prompt":"hi","prompt_file":"f.txt"}],'
                '"models":[{"model":"fake"}]}'
            ),
            "must use either 'prompt' or 'prompt_file'",
        ),
        (
            '{"prompts":[{"name":"x","prompt_file":""}],"models":[{"model":"fake"}]}',
            "requires a non-empty 'prompt_file'",
        ),
        (
            (
                '{"prompts":[{"name":"x","prompt_file":"/etc/passwd"}],'
                '"models":[{"model":"fake"}]}'
            ),
            "prompt_file must be relative",
        ),
        (
            (
                '{"prompts":[{"name":"x","prompt_file":"missing.txt"}],'
                '"models":[{"model":"fake"}]}'
            ),
            "does not exist or is not a file",
        ),
        (
            '{"prompts":[{"name":"x"}],"models":[{"model":"fake"}]}',
            "requires a non-empty 'prompt'",
        ),
        (
            (
                '{"prompts":[{"name":"x","prompt":"a"},{"name":"x","prompt":"b"}],'
                '"models":[{"model":"fake"}]}'
            ),
            "custom prompt names must be unique",
        ),
        ('{"prompt":"hi"}', "requires 'models' or 'discovery'"),
        (
            '{"prompt":"hi","models":["missing-alias"]}',
            "unknown alias 'missing-alias'",
        ),
        (
            '{"prompt":"hi","models":[{"name":"x"}]}',
            r"models\[0\] requires 'model'",
        ),
    ],
)
def test_load_config_rejects_malformed_configs(tmp_path, payload, match):
    path = tmp_path / "benchmark.json"
    path.write_text(payload)

    with pytest.raises(ValueError, match=match):
        load_config(path)


def test_select_custom_prompt_rejects_unknown_name_and_lists_available():
    config = {"prompts": [{"name": "csv-review", "prompt": "Review this CSV"}]}

    with pytest.raises(
        ValueError, match="unknown custom prompt 'missing'; choose csv-review"
    ):
        select_custom_prompt(config, "missing")


def test_custom_prompt_profile_maps_exact_validation():
    profile = custom_prompt_profile(
        {"name": "label", "prompt": "Classify", "validation": {"exact": "billing"}}
    )
    assert profile["cases"][0]["evaluator"] == {"type": "exact", "expected": "billing"}


def test_select_test_profiles_rejects_duplicate_and_colliding_custom_prompt_names():
    with pytest.raises(ValueError, match="duplicate custom prompt names: dup"):
        select_test_profiles(
            {
                "prompts": [
                    {"name": "dup", "prompt": "a"},
                    {"name": "dup", "prompt": "b"},
                ]
            },
            "dup",
        )

    with pytest.raises(ValueError, match="collide with built-in profiles"):
        select_test_profiles(
            {"prompts": [{"name": "numeric-instruction-check", "prompt": "a"}]},
            "numeric-instruction-check",
        )


def test_select_test_profiles_rejects_unknown_profile_names():
    with pytest.raises(ValueError, match="unknown profiles: bogus"):
        select_test_profiles({}, "bogus")


def test_select_test_profiles_deduplicates_selected_custom_prompts_in_order():
    profiles = select_test_profiles(
        {"prompts": [{"name": "greet", "prompt": "Say hello"}]},
        "greet,greet",
    )

    assert [profile["name"] for profile in profiles] == ["greet"]


def test_plain_prompt_regex_validation_records_the_failure_reason(monkeypatch):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": 2,
                "response": "no match here",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )

    result = run_benchmark(
        {
            "prompt": "test",
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 0,
            "repetitions": 1,
            "validation": {"regex": r"^\d+$"},
        }
    )

    sample = result["models"][0]["samples"][0]
    assert sample["valid_output"] is False
    assert "did not match regex" in sample["evaluation_error"]


def test_validate_config_validations_allows_none_and_rejects_non_dict_validation():
    validate_config_validations({"validation": None})

    with pytest.raises(ValueError, match="validation must be an object"):
        validate_config_validations({"validation": "not-a-dict"})


def test_validate_config_validations_rejects_duplicate_prompt_names():
    with pytest.raises(ValueError, match="duplicate custom prompt names: dup"):
        validate_config_validations(
            {
                "prompts": [
                    {"name": "dup", "prompt": "a"},
                    {"name": "dup", "prompt": "b"},
                ]
            }
        )


def test_client_creation_failure_falls_back_to_unavailable_client(monkeypatch):
    def _raise(model, timeout):
        raise OSError("could not connect")

    monkeypatch.setattr("llm_preflight.runner.create_client", _raise)

    result = run_benchmark(
        {
            "prompt": "test",
            "models": [
                {"provider": "openai", "model": "fake", "base_url": "https://x.test"}
            ],
            "warmups": 0,
            "repetitions": 1,
        }
    )

    model = result["models"][0]
    assert model["base_url"] == "https://x.test"
    sample = model["samples"][0]
    assert sample["ok"] is False
    assert "could not connect" in sample["error"]


def test_profile_progress_callback_returns_none_without_a_callback():
    assert _profile_progress_callback(None, "quick-migration-check") is None


def test_run_profiles_execute_one_warmup_request_per_profile(monkeypatch):
    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": 7,
                "response": "billing",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )

    result = run_benchmark(
        {
            "models": [{"provider": "openai", "model": "fake"}],
            "warmups": 1,
            "suite_repetitions": 1,
        },
        profile_selector="classification",
    )

    assert result["models"][0]["warmup_summary"]["requests"] == 1


def test_run_benchmark_requires_a_prompt_or_selected_profiles():
    with pytest.raises(ValueError, match="select a custom prompt"):
        run_benchmark({"models": [{"model": "fake"}]})


def test_run_benchmark_requires_at_least_one_resolved_model():
    with pytest.raises(ValueError, match="model discovery returned no models"):
        run_benchmark({"prompt": "hi", "models": []})


def test_failed_tests_falls_back_to_dash_when_nothing_specific_is_recorded():
    assert _failed_tests({}) == "-"


def test_console_report_profile_mode_renders_quality_and_reliability_columns():
    result = {
        "benchmark": "console-profiles",
        "run_id": "abc",
        "timestamp": "2026-01-01T00:00:00Z",
        "prompt_sha256": "1234567890abcdef",
        "models": [
            {
                "name": "model-a",
                "profiles": [
                    {
                        "name": "exact-routing-check",
                        "summary": {
                            "requests": 3,
                            "quality_score": 1.0,
                            "valid_output_rate": 1.0,
                            "success_rate": 1.0,
                            "latency_seconds": {"p95": 1.2},
                            "ttft_seconds": {"p50": 0.1},
                            "output_tokens_per_second": {"p50": 10},
                            "estimated_cost_usd": 0.0002,
                        },
                    }
                ],
            }
        ],
    }

    rendered = console_report(result)

    assert "Profile" in rendered
    assert "Reliable" in rendered
    assert "exact-routing-check" in rendered
    assert "100%" in rendered


def test_executive_summary_handles_zero_latency_observations():
    result = {
        "cost_confidence": "complete",
        "benchmark": "mock",
        "run_id": "zero",
        "timestamp": "2026-01-01T00:00:00Z",
        "prompt_sha256": "0123456789abcdef",
        "models": [
            {
                "name": "instant",
                "provider": "openai_compatible",
                "summary": {
                    "requests": 1,
                    "successful": 1,
                    "failed": 0,
                    "success_rate": 1,
                    "valid_output_rate": 1,
                    "latency_seconds": {"mean": 0.0, "p50": 0.0, "p95": 0.0},
                    "ttft_seconds": {"p50": 0.0},
                    "output_tokens_per_second": {"p50": None},
                    "estimated_cost_usd": 0.001,
                },
            }
        ],
    }

    assert "- Best value: **instant**" in report(result)


def test_selected_custom_prompt_keeps_every_configured_prompt_in_the_result():
    config = {
        "prompts": [
            {"name": "p1", "prompt": "One.", "validation": {"exact": "ok"}},
            {"name": "p2", "prompt": "Two.", "validation": {"exact": "ok"}},
        ],
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
        "repetitions": 1,
        "warmups": 0,
    }

    result = run_benchmark(select_custom_prompt(config, "p1"))

    assert len(result["source_config"]["prompts"]) == 2


def test_selected_prompt_validation_does_not_inherit_top_level_fixtures():
    config = {
        "prompt": "Top.",
        "validation": {"exact": "alpha"},
        "validation_fixtures": [
            {"name": "ok", "response": "alpha", "expect": "pass"},
            {"name": "bad", "response": "beta", "expect": "fail"},
        ],
        "prompts": [
            {"name": "p2", "prompt": "Two.", "validation": {"regex": "^gamma$"}}
        ],
        "models": [{"provider": "mock", "model": "local", "response": "gamma"}],
    }

    selected = select_custom_prompt(config, "p2")

    assert "validation_fixtures" not in selected
    report = check_contract(selected)
    assert report["ok"] is True
    assert report["fixtures"] == []


def test_selected_prompt_without_its_own_validation_keeps_top_level_fixtures_once():
    config = {
        "prompt": "Top.",
        "validation": {"exact": "alpha"},
        "validation_fixtures": [
            {"name": "ok", "response": "alpha", "expect": "pass"},
            {"name": "bad", "response": "beta", "expect": "fail"},
        ],
        "prompts": [{"name": "q", "prompt": "Q."}],
        "models": [{"provider": "mock", "model": "local", "response": "alpha"}],
    }

    selected = select_custom_prompt(config, "q")

    assert selected["validation"] == {"exact": "alpha"}
    assert len(selected["validation_fixtures"]) == 2
    report = check_contract(selected)
    assert report["ok"] is True
    assert len(report["fixtures"]) == 2
    assert report["prompt_fixtures"] == []


# Pinned from llm-preflight 2.19.1 running
# `llm-preflight tests/fixtures/two-prompts.json --prompt p1 --no-save --json`.
PUBLISHED_2_19_1_CONTRACT_SHA256 = (
    "d72abff162b411837c1353c3615086763f6517ed7492e14119ea26b32b0f54c9"
)


def test_prompt_selection_keeps_the_published_contract_fingerprint():
    config = load_config(Path("tests/fixtures/two-prompts.json"))

    result = run_benchmark(select_custom_prompt(config, "p1"))

    assert result["provenance"]["contract_sha256"] == PUBLISHED_2_19_1_CONTRACT_SHA256


MODELS = [{"provider": "mock", "model": "local", "response": "ok"}]


def _write_config(tmp_path, config):
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config))
    return path


@pytest.mark.parametrize("config", [[], "text", None])
def test_load_config_rejects_a_config_that_is_not_an_object(tmp_path, config):
    with pytest.raises(ValueError, match="config must be a JSON object, got"):
        load_config(_write_config(tmp_path, config))


@pytest.mark.parametrize("profiles", [5, {"a": 1}, [{"a": 1}], [5], [""]])
def test_load_config_rejects_malformed_profiles(tmp_path, profiles):
    config = {"prompt": "hi", "models": MODELS, "profiles": profiles}
    with pytest.raises(ValueError, match="'profiles' must be a string or a list"):
        load_config(_write_config(tmp_path, config))


@pytest.mark.parametrize("models", [5, True, 1.5, 0, False])
def test_load_config_rejects_numeric_models(tmp_path, models):
    config = {"prompt": "hi", "models": models, "discovery": {"provider": "mock"}}
    with pytest.raises(ValueError, match="'models' must be a list, got"):
        load_config(_write_config(tmp_path, config))


@pytest.mark.parametrize("presets", [5, None, False])
def test_load_config_rejects_malformed_presets(tmp_path, presets):
    config = {"prompt": "hi", "models": MODELS, "presets": presets}
    got = "null" if presets is None else type(presets).__name__
    with pytest.raises(ValueError) as error:
        load_config(_write_config(tmp_path, config))
    assert str(error.value) == f"'presets' must be a list of strings, got {got}"


@pytest.mark.parametrize(
    ("entry", "got"),
    [
        (7, "int"),
        (None, "null"),
        (True, "bool"),
        (["hidden-value"], "list"),
        ({"k": "hidden-value"}, "dict"),
    ],
)
@pytest.mark.parametrize(
    ("path", "extra"),
    [
        ("presets[1]", lambda names: {"presets": names}),
        (
            "prompts[1].presets[1]",
            lambda names: {
                "prompts": [
                    {"name": "a", "prompt": "x"},
                    {"name": "b", "prompt": "y", "presets": names},
                ]
            },
        ),
        (
            "discovery[0].require_parameters[1]",
            lambda names: {
                "discovery": [{"provider": "mock", "require_parameters": names}]
            },
        ),
        (
            "environments.ci.presets[1]",
            lambda names: {"environments": {"ci": {"presets": names}}},
        ),
    ],
)
def test_load_config_names_a_list_entry_that_is_not_text(
    tmp_path, path, extra, entry, got
):
    config = {"models": MODELS, **extra(["json", entry])}
    if "prompts" not in config:
        config["prompt"] = "hi"
    with pytest.raises(ValueError) as error:
        load_config(_write_config(tmp_path, config))
    assert str(error.value) == f"'{path}' must be a string, got {got}"
    assert "hidden-value" not in str(error.value)


@pytest.mark.parametrize(("value", "got"), [("tools", "str"), (5, "int")])
def test_load_config_refuses_require_parameters_that_is_not_a_list(
    tmp_path, value, got
):
    config = {
        "prompt": "hi",
        "models": MODELS,
        "discovery": [{"provider": "mock", "require_parameters": value}],
    }
    with pytest.raises(ValueError) as error:
        load_config(_write_config(tmp_path, config))
    assert str(error.value) == (
        f"'discovery[0].require_parameters' must be a list of strings, got {got}"
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"profiles": ""},
        {"profiles": []},
        {"presets": []},
        {"presets": ["json"]},
        {"discovery": [{"provider": "mock", "require_parameters": []}]},
        {"discovery": [{"provider": "mock", "require_parameters": ["tools"]}]},
    ],
)
def test_load_config_keeps_values_that_loaded_before(tmp_path, extra):
    config = {"prompt": "hi", "models": MODELS, **extra}
    assert load_config(_write_config(tmp_path, config))["prompt"] == "hi"


@pytest.mark.parametrize(
    ("extra", "setting"),
    [
        ({"profiles": {}}, "profiles"),
        ({"profiles": None}, "profiles"),
        ({"profiles": 0}, "profiles"),
        ({"presets": ""}, "presets"),
        ({"presets": {"structured": True}}, "presets"),
        ({"presets": "fast"}, "presets"),
    ],
)
def test_load_config_refuses_a_loosely_written_value(tmp_path, extra, setting):
    config = {"prompt": "hi", "models": MODELS, **extra}
    with pytest.raises(ValueError, match=f"'{setting}' must be"):
        load_config(_write_config(tmp_path, config))


@pytest.mark.parametrize("presets", [5, None, False, 0, "", {}, "fast"])
def test_load_config_refuses_prompt_presets_that_are_not_a_list(tmp_path, presets):
    config = {
        "models": MODELS,
        "prompts": [{"name": "a", "prompt": "x", "presets": presets}],
    }
    with pytest.raises(ValueError, match=r"'prompts\[0\].presets' must be"):
        load_config(_write_config(tmp_path, config))


def _mistral_agent_smoke_config(models):
    return {
        "name": "mistral-builtin",
        "request": {
            "temperature": 0,
            "max_output_tokens": 128,
            "provider_options": {"mistral": {"top_p": 1}},
        },
        "models": models,
        "warmups": 0,
        "suite_repetitions": 1,
    }


def _capture_runs(monkeypatch):
    captured = []

    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            captured.append(dict(options))
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 1,
                "output_tokens": 1,
                "response_chars": 2,
                "response": "ok",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    return captured


def test_agent_smoke_run_on_mistral_large_4_sends_top_p_one(monkeypatch):
    captured = _capture_runs(monkeypatch)
    config = _mistral_agent_smoke_config(
        [{"provider": "mistral", "model": "mistral-large-4"}]
    )
    run_benchmark(config, "agent-smoke")
    assert captured
    for options in captured:
        assert options["temperature"] == 0
        assert options["provider_options"]["mistral"]["top_p"] == 1


def test_models_filter_without_mistral_large_4_keeps_fingerprints(monkeypatch):
    from llm_preflight.contracts import request_fingerprint

    captured = _capture_runs(monkeypatch)
    models = [{"provider": "openai", "model": "gpt-5.5"}]
    result = run_benchmark(_mistral_agent_smoke_config(models), "agent-smoke")
    sent = {request_fingerprint(options) for options in captured}
    assert sent == {e["request_sha256"] for e in result["provenance"]["prompts"]}
    structured = [
        options["provider_options"]["mistral"]
        for options in captured
        if "response_format" in options["provider_options"].get("mistral", {})
    ]
    assert structured
    assert all("top_p" not in mistral for mistral in structured)


@pytest.mark.parametrize(
    ("counts", "field"),
    [
        ({"warmups": -100, "repetitions": 100}, "warmups"),
        ({"repetitions": -5, "warmups": 5}, "repetitions"),
    ],
)
def test_run_benchmark_sends_no_request_for_a_negative_run_count(
    monkeypatch, counts, field
):
    built = []
    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda model, _timeout: built.append(model),
    )
    config = {"prompt": "hi", "models": [{"provider": "mock", "model": "m"}], **counts}

    with pytest.raises(ValueError, match=f"'{field}' must be a non-negative integer"):
        run_benchmark(config)

    assert built == []


@pytest.mark.parametrize("field", ["warmups", "repetitions", "suite_repetitions"])
def test_run_counts_reject_a_negative_value_naming_the_field(field):
    with pytest.raises(ValueError, match=f"'{field}' .* got -1"):
        run_counts({field: -1})


def test_run_counts_apply_the_run_defaults_and_accept_zero():
    assert run_counts({}) == (1, 5, 1)
    assert run_counts({"warmups": 0, "repetitions": 0, "suite_repetitions": 0}) == (
        0,
        0,
        0,
    )


@pytest.mark.parametrize("value", [0, -1, "abc", None])
def test_run_benchmark_sends_no_request_for_a_concurrency_below_one(monkeypatch, value):
    built = []
    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda model, _timeout: built.append(model),
    )
    config = {
        "prompt": "hi",
        "models": [{"provider": "mock", "model": "m"}],
        "warmups": 2,
        "concurrency": value,
    }

    with pytest.raises(
        ValueError, match="'concurrency' must be an integer of at least 1"
    ):
        run_benchmark(config)

    assert built == []


def test_validate_config_validations_refuses_concurrency_zero():
    with pytest.raises(ValueError, match=r"'concurrency' .* got 0"):
        validate_config_validations({"concurrency": 0})


def test_benchmark_run_lock_refuses_without_fcntl(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "fcntl", None)
    output_dir = tmp_path / "results"

    with (
        pytest.raises(ValueError, match="Linux or macOS"),
        benchmark_run_lock(output_dir),
    ):
        pass

    assert not output_dir.exists()


def test_validate_config_validations_compiles_regex() -> None:
    base = {"prompt": "x", "repetitions": 1, "warmups": 0}
    validate_config_validations({**base, "validation": {"regex": "^ok$"}})
    with pytest.raises(ValueError, match=r"validation\.regex is not a valid regex"):
        validate_config_validations({**base, "validation": {"regex": "("}})
    with pytest.raises(ValueError, match=r"validation\.regex must be a string"):
        validate_config_validations({**base, "validation": {"regex": 3}})


@pytest.mark.parametrize(
    "pattern",
    ["a{4294967296}", "(" * 2000 + ")" * 2000],
    ids=["repeat-overflow", "deep-nesting"],
)
def test_validate_config_validations_rejects_uncompilable_regex(pattern) -> None:
    config = {"prompt": "x", "validation": {"regex": pattern}}
    with pytest.raises(ValueError, match=r"validation\.regex is not a valid regex"):
        validate_config_validations(config)


def _answer_beta(monkeypatch):
    """A billable provider that always answers `beta`."""

    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test/v1"}

        def run(self, prompt, options):
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": 4,
                "response": "beta",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )


def _inheriting_config(rule):
    return {
        "validation": {"exact": "alpha"},
        "prompts": [{"name": "p", "prompt": "Answer.", **rule}],
        "models": [
            {
                "provider": "openai_compatible",
                "model": "m",
                "base_url": "https://example.test/v1",
                "input_cost_per_million": 1,
                "output_cost_per_million": 1,
            }
        ],
        "warmups": 0,
        "suite_repetitions": 1,
    }


@pytest.mark.parametrize("selected_by", ["--tests", "profiles"])
@pytest.mark.parametrize(
    ("rule", "exit_code"),
    [
        ({}, 1),
        ({"validation": None}, 1),
        ({"validation": {"exact": "beta"}}, 0),
        ({"validation": {}}, 0),
    ],
    ids=["no-rule", "null-rule", "own-rule", "own-empty-rule"],
)
@pytest.mark.usefixtures("own_results")
def test_tests_applies_the_top_level_validation(
    tmp_path, monkeypatch, selected_by, rule, exit_code
):
    _answer_beta(monkeypatch)
    config = _inheriting_config(rule)
    arguments = ["--tests", "p"]
    if selected_by == "profiles":
        config["profiles"] = ["p"]
        arguments = []
    path = _write_config(tmp_path, config)
    argv = ["llm-preflight", str(path), *arguments]
    monkeypatch.setattr(sys, "argv", [*argv, "--ci", "--no-save", "--no-env-file"])

    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    else:
        code = 0

    assert code == exit_code


@pytest.mark.parametrize(
    ("validation", "selector"),
    [
        ({"exact": "alpha"}, None),
        ({"exact": "alpha"}, "classification"),
        ({"exact": "alpha"}, "own"),
        (None, "p"),
    ],
    ids=["default", "built-in", "own-rule", "no-rule"],
)
def test_contract_hash_is_unchanged_without_an_inherited_rule(validation, selector):
    config = _inheriting_config({})
    config["prompts"].append(
        {"name": "own", "prompt": "Own.", "validation": {"exact": "beta"}}
    )
    config["validation"] = validation
    profiles = select_test_profiles(config, selector) if selector else []
    models = config["models"]

    assert (
        provenance(config, models, "", profiles)["contract_sha256"]
        == provenance(config, models, "")["contract_sha256"]
    )


def test_contract_hash_changes_with_an_inherited_rule():
    config = _inheriting_config({})
    profiles = select_test_profiles(config, "p")
    models = config["models"]

    assert (
        provenance(config, models, "", profiles)["contract_sha256"]
        != provenance(config, models, "")["contract_sha256"]
    )


@pytest.mark.parametrize("required", [False, True])
def test_text_price_sends_no_request(required, monkeypatch):
    sent = []

    class FakeClient:
        model: ClassVar = {"base_url": "https://llm.example.test/v1"}

        def run(self, prompt, options):
            sent.append(prompt)
            return {"ok": False, "error": "unused"}

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    config = {
        "prompt": "hi",
        "repetitions": 1,
        "warmups": 0,
        "require_current_pricing": required,
        "models": [
            {
                "provider": "openai_compatible",
                "model": "priced-model",
                "base_url": "https://llm.example.test/v1",
                "input_cost_per_million": "5",
                "output_cost_per_million": 5,
            }
        ],
    }

    with pytest.raises(ValueError, match="input_cost_per_million must be"):
        run_benchmark(config)
    assert sent == []


def _prompt_a_with_profiles(top):
    """`--prompt a` on a config whose `profiles` send only the rule-less `b`."""
    config = _inheriting_config({})
    config["prompts"] = [
        {"name": "a", "prompt": "A.", "validation": {"exact": "alpha"}},
        {"name": "b", "prompt": "B."},
    ]
    config["profiles"] = ["b"]
    config["validation"] = top
    config["repetitions"] = 1
    return config


def _record_prompts(monkeypatch):
    """A billable provider that answers `beta` and keeps the prompts it received."""
    sent = []

    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test/v1"}

        def run(self, prompt, options):
            sent.append(prompt)
            return {
                "ok": True,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": 4,
                "response": "beta",
                "error": None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    return sent


def _cli_exit_code(monkeypatch, path, *arguments):
    argv = ["llm-preflight", str(path), *arguments, "--no-env-file"]
    monkeypatch.setattr(sys, "argv", argv)
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code
    return 0


@pytest.mark.parametrize(
    ("top", "a_rule", "exit_code"),
    [
        ({"exact": "beta"}, {"exact": "alpha"}, 1),
        ({"exact": "alpha"}, {"exact": "beta"}, 0),
        ({"exact": "beta"}, None, 0),
    ],
    ids=["own-rule-fails", "own-rule-passes", "top-level-rule"],
)
@pytest.mark.parametrize("extra", [(), ("--smoke",)], ids=["run", "smoke"])
@pytest.mark.usefixtures("own_results")
def test_prompt_sends_only_the_named_prompt_beside_profiles(
    tmp_path, monkeypatch, top, a_rule, exit_code, extra
):
    sent = _record_prompts(monkeypatch)
    config = _prompt_a_with_profiles(top)
    config["prompts"][0].pop("validation")
    if a_rule:
        config["prompts"][0]["validation"] = a_rule
    path = _write_config(tmp_path, config)

    code = _cli_exit_code(
        monkeypatch, path, "--prompt", "a", "--ci", "--no-save", *extra
    )

    assert code == exit_code
    assert sent == ["A."]


@pytest.mark.parametrize("profiles", [["b"], ["a", "b"], "all"])
@pytest.mark.usefixtures("own_results")
def test_prompt_replaces_any_configured_profiles(tmp_path, monkeypatch, profiles):
    sent = _record_prompts(monkeypatch)
    config = _prompt_a_with_profiles({"exact": "beta"})
    config["profiles"] = profiles
    path = _write_config(tmp_path, config)

    _cli_exit_code(monkeypatch, path, "--prompt", "a", "--no-save")

    assert sent == ["A."]


@pytest.mark.usefixtures("own_results")
def test_prompt_replaces_profiles_set_by_the_chosen_environment(tmp_path, monkeypatch):
    sent = _record_prompts(monkeypatch)
    config = _prompt_a_with_profiles({"exact": "beta"})
    del config["profiles"]
    config["environments"] = {"ci": {"profiles": ["b"]}}
    path = _write_config(tmp_path, config)

    _cli_exit_code(monkeypatch, path, "--env", "ci", "--prompt", "a", "--no-save")

    assert sent == ["A."]


@pytest.mark.usefixtures("own_results")
def test_dry_run_under_prompt_plans_the_named_prompt_beside_profiles(
    tmp_path, monkeypatch, capsys
):
    sent = _record_prompts(monkeypatch)
    config = _prompt_a_with_profiles({"exact": "beta"})
    config["repetitions"] = 3
    path = _write_config(tmp_path, config)

    _cli_exit_code(monkeypatch, path, "--prompt", "a", "--dry-run", "--json")
    plan = json.loads(capsys.readouterr().out)
    _cli_exit_code(monkeypatch, path, "--prompt", "a", "--no-save")

    assert plan["tests"] == ["a"]
    assert plan["requests"] == 3
    assert sent == ["A."] * 3


def test_select_custom_prompt_drops_profiles_without_changing_the_config():
    config = _prompt_a_with_profiles({"exact": "beta"})

    selected = select_custom_prompt(config, "a")

    assert "profiles" not in selected
    assert config["profiles"] == ["b"]


def test_fixtures_of_the_selected_prompt_stay_with_its_rule_beside_profiles():
    config = _prompt_a_with_profiles({"exact": "beta"})
    config["validation_fixtures"] = [
        {"name": "top", "response": "beta", "expect": "pass"},
        {"name": "top-bad", "response": "no", "expect": "fail"},
    ]
    config["prompts"][0]["validation_fixtures"] = _fixtures("alpha")

    report = check_contract(select_custom_prompt(config, "a"))

    assert report["ok"] is True
    assert [item["name"] for item in report["fixtures"]] == ["alpha-ok", "alpha-other"]
    assert report["prompt_fixtures"] == []


def _contract_check_a(tmp_path, monkeypatch, capsys, config):
    """Run `--contract-check --prompt a`; the exit code and captured output."""
    path = _write_config(tmp_path, config)
    argv = ["llm-preflight", str(path), "--prompt", "a", "--contract-check"]
    monkeypatch.setattr(sys, "argv", [*argv, "--json", "--no-env-file"])
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    else:
        code = 0
    return code, capsys.readouterr()


def _fixtures(accepted):
    return [
        {"name": f"{accepted}-ok", "response": accepted, "expect": "pass"},
        {"name": f"{accepted}-other", "response": "no", "expect": "fail"},
    ]


def test_contract_check_under_prompt_needs_its_own_fixtures_beside_profiles(
    tmp_path, monkeypatch, capsys
):
    config = _prompt_a_with_profiles({"exact": "beta"})
    config["validation_fixtures"] = _fixtures("beta")

    code, output = _contract_check_a(tmp_path, monkeypatch, capsys, config)

    assert code == 2
    assert "--contract-check requires validation_fixtures" in output.err


def test_contract_check_under_prompt_ignores_top_level_fixtures_beside_profiles(
    tmp_path, monkeypatch, capsys
):
    config = _prompt_a_with_profiles({"exact": "beta"})
    wrong = {"name": "wrong", "response": "no", "expect": "pass"}
    config["validation_fixtures"] = [*_fixtures("beta"), wrong]
    config["prompts"][0]["validation_fixtures"] = _fixtures("alpha")

    code, output = _contract_check_a(tmp_path, monkeypatch, capsys, config)

    report = json.loads(output.out)
    assert code == 0
    assert [item["name"] for item in report["fixtures"]] == ["alpha-ok", "alpha-other"]
    assert report["prompt_fixtures"] == []


@pytest.mark.parametrize("request_fails", [False, True])
def test_prompt_and_test_runs_judge_a_reply_the_same_way(monkeypatch, request_fails):
    """One reply, or one failed request, gets one verdict in both kinds of run."""

    class FakeClient:
        model: ClassVar = {"base_url": "https://example.test"}

        def run(self, prompt, options):
            response = "" if request_fails else 'Sure:\n```json\n{"route":"a"}\n```'
            return {
                "ok": not request_fails,
                "latency_seconds": 1,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": len(response),
                "response": response,
                "error": "boom" if request_fails else None,
            }

    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda model, timeout: FakeClient()
    )
    validation = {"consumer": "fenced_ok", "json_schema": {"type": "object"}}
    base = {
        "models": [{"provider": "openai", "model": "fake"}],
        "warmups": 0,
        "save_responses": True,
    }

    prompt_run = run_benchmark(
        {**base, "prompt": "Route.", "validation": validation, "repetitions": 1}
    )
    test_run = run_benchmark(
        {
            **base,
            "suite_repetitions": 1,
            "prompts": [
                {"name": "routing", "prompt": "Route.", "validation": validation}
            ],
        },
        profile_selector="routing",
    )

    prompt_sample = prompt_run["models"][0]["samples"][0]
    test_sample = test_run["models"][0]["samples"][0]
    only_test_runs_record = {"case_id", "quality_score"}
    assert prompt_sample == {
        key: value
        for key, value in test_sample.items()
        if key not in only_test_runs_record
    }


def _run_over_stubbed_transport(
    monkeypatch, finish_reason="stop", prompt_tokens=100, **config
):
    event = {
        "choices": [{"delta": {"content": "ok"}, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 20},
    }
    body = ("data: " + json.dumps(event) + "\n\ndata: [DONE]\n").encode()
    sent = []

    def transport(request, timeout):
        sent.append(json.loads(request.data))
        return io.BytesIO(body)

    monkeypatch.setattr("llm_preflight.client.open_public_url", transport)
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )
    model = {
        "provider": "openai_compatible",
        "model": "priced-model",
        "base_url": "https://llm.example.test/v1",
        "api_key_env": None,
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
        **config.pop("model", {}),
    }
    config = {"prompt": "hi", "repetitions": 1, "warmups": 0, **config}
    return run_benchmark({**config, "models": [model]}), sent


def _sse(*events):
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


_CHAT_REPLY = _sse(
    {
        "choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }
)
_COHERE_REPLY = _sse(
    {"type": "content-delta", "delta": {"message": {"content": {"text": "ok"}}}},
    {
        "type": "message-end",
        "delta": {
            "finish_reason": "COMPLETE",
            "usage": {"billed_units": {"input_tokens": 100, "output_tokens": 20}},
        },
    },
)
_ANTHROPIC_REPLY = _sse(
    {"type": "message_start", "message": {"usage": {"input_tokens": 100}}},
    {"type": "content_block_delta", "delta": {"text": "ok"}},
    {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn"},
        "usage": {"output_tokens": 20},
    },
    {"type": "message_stop"},
)
_GEMINI_REPLY = _sse(
    {
        "candidates": [
            {"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}
        ],
        "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 20},
    }
)
_RESPONSES_REPLY = json.dumps(
    {
        "status": "completed",
        "output_text": "ok",
        "usage": {"input_tokens": 100, "output_tokens": 20},
    }
).encode()
_CLIENT_REPLIES = [
    ({"provider": "openai_compatible", "model": "m"}, _CHAT_REPLY),
    ({"provider": "mistral", "model": "m"}, _CHAT_REPLY),
    ({"provider": "foundry", "model": "m"}, _CHAT_REPLY),
    ({"provider": "zai", "model": "m"}, _CHAT_REPLY),
    ({"provider": "cohere", "model": "m"}, _COHERE_REPLY),
    ({"provider": "anthropic", "model": "claude-sonnet-4-6"}, _ANTHROPIC_REPLY),
    ({"provider": "gemini", "model": "m"}, _GEMINI_REPLY),
    (
        {"provider": "openai", "model": "m", "adapter": "openai_responses"},
        _RESPONSES_REPLY,
    ),
]


def _client_sample(monkeypatch, model, reply, provider_options):
    monkeypatch.setattr(
        "llm_preflight.client.open_public_url",
        lambda request, timeout: io.BytesIO(reply),
    )
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )
    route = {"base_url": "https://llm.example.test/openai/v1", "api_key_env": None}
    client = create_client({**route, **model}, 10)
    sample = client.run("hi", {"provider_options": provider_options})
    assert sample["ok"], sample["error"]
    return client, sample


def test_unpriced_tier_is_marked_by_every_client(monkeypatch):
    seen = set()
    for model, reply in _CLIENT_REPLIES:
        # An owner price for one tier holds only for a request that asks for it.
        priced = {**model, "pricing_metadata": {"service_tier": "priority"}}
        client, sample = _client_sample(monkeypatch, priced, reply, {})
        seen.add(type(client))
        assert sample.get("unpriced_tier"), type(client).__name__

    def subclasses(cls):
        return {cls, *(s for c in cls.__subclasses__() for s in subclasses(c))}

    assert seen == subclasses(ProviderClient) - {ProviderClient, MockClient}


@pytest.mark.parametrize("tier", ["priority", "flex", "default", None])
def test_responses_route_marks_the_requested_tier(monkeypatch, tier):
    model = {"provider": "openai", "model": "m", "adapter": "openai_responses"}
    options = {} if tier is None else {"service_tier": tier}

    _, sample = _client_sample(monkeypatch, model, _RESPONSES_REPLY, options)

    assert sample.get("unpriced_tier", False) is (tier in ("priority", "flex"))


@pytest.mark.parametrize(
    "finish_reason,warmups", [("stop", 0), ("length", 0), ("stop", 1)]
)
def test_dearer_tier_result_is_never_complete(monkeypatch, finish_reason, warmups):
    result, _ = _run_over_stubbed_transport(
        monkeypatch,
        finish_reason,
        warmups=warmups,
        request={"provider_options": {"service_tier": "priority"}},
    )

    model = result["models"][0]
    assert result["cost_confidence"] == "unknown"
    assert model["summary"]["estimated_cost_usd"] is None
    assert model["summary"]["cost_coverage"]["missing_price_requests"] == 1
    assert all(sample["unpriced_tier"] for sample in model["samples"])
    if warmups:
        assert model["warmup_summary"]["cost_coverage"]["missing_price_requests"] == 1


_HOSTED_CASES = [
    ({"provider": "openrouter", "model": "vendor/model:online"}, {}),
    (
        {"model": "vendor/model:online", "base_url": "https://openrouter.ai/api/v1"},
        {},
    ),
    ({}, {"plugins": [{"id": "web"}]}),
    ({}, {"web_search_options": {}}),
    ({}, {"search_parameters": {}}),
    ({}, {"enable_search": True}),
    ({}, {"mcp_servers": [{"url": "https://mcp.example.test"}]}),
    ({}, {"data_sources": [{"type": "azure_search"}]}),
    ({}, {"tools": [{"type": "web_search"}]}),
]


@pytest.mark.parametrize("warmups", [0, 1])
@pytest.mark.parametrize("model_config,provider_options", _HOSTED_CASES)
def test_hosted_tool_result_is_never_complete(
    monkeypatch, model_config, provider_options, warmups
):
    result, _ = _run_over_stubbed_transport(
        monkeypatch,
        warmups=warmups,
        model=model_config,
        request={"provider_options": provider_options},
    )

    model = result["models"][0]
    coverage = model["summary"]["cost_coverage"]
    assert result["cost_confidence"] == "unknown"
    assert result["decision"]["state"] == "inconclusive"
    assert model["summary"]["estimated_cost_usd"] is None
    assert model["summary"]["priced_cost_usd"] is None
    assert coverage["missing_price_requests"] == 1
    assert coverage["unpriced_hosted_tool_requests"] == 1
    assert all(sample["unpriced_hosted_tool"] for sample in model["samples"])
    if warmups:
        warmup = model["warmup_summary"]
        assert warmup["estimated_cost_usd"] is None
        assert warmup["cost_coverage"]["unpriced_hosted_tool_requests"] == 1


@pytest.mark.parametrize("warmups", [0, 1])
@pytest.mark.parametrize(
    "provider_options",
    [
        {},
        {"plugins": []},
        {"search_parameters": {"mode": "off"}},
        {"tools": [{"type": "function", "function": {"name": "f"}}]},
        {"previous_response_id": "resp_1"},
    ],
)
def test_switched_off_and_own_tools_keep_a_complete_cost(
    monkeypatch, provider_options, warmups
):
    result, _ = _run_over_stubbed_transport(
        monkeypatch,
        warmups=warmups,
        request={"provider_options": provider_options},
    )

    model = result["models"][0]
    assert result["cost_confidence"] == "complete"
    assert result["decision"]["state"] == "pass"
    assert model["summary"]["estimated_cost_usd"] == pytest.approx(0.00014)
    assert "unpriced_hosted_tool_requests" not in model["summary"]["cost_coverage"]
    assert not any("unpriced_hosted_tool" in sample for sample in model["samples"])


def test_cut_off_reply_of_a_hosted_tool_request_is_marked(monkeypatch):
    result, _ = _run_over_stubbed_transport(
        monkeypatch,
        "length",
        request={"provider_options": {"plugins": [{"id": "web"}]}},
    )

    assert result["cost_confidence"] == "unknown"
    assert result["models"][0]["samples"][0]["unpriced_hosted_tool"] is True


def test_hosted_tool_leaves_the_other_model_priced(monkeypatch):
    # Stubs the transport both models below use.
    _run_over_stubbed_transport(monkeypatch)
    plain = {
        "provider": "openai_compatible",
        "model": "priced-model",
        "base_url": "https://llm.example.test/v1",
        "api_key_env": None,
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
    }
    hosted = {
        **plain,
        "provider": "openrouter",
        "model": "vendor/model:online",
    }

    result = run_benchmark(
        {"prompt": "hi", "repetitions": 1, "warmups": 0, "models": [plain, hosted]}
    )

    assert result["cost_confidence"] == "partial"
    assert result["total_estimated_cost_usd"] is None
    assert result["priced_cost_usd"] == pytest.approx(0.00014)


def test_hosted_tool_is_marked_by_every_client(monkeypatch):
    seen = set()
    for model, reply in _CLIENT_REPLIES:
        # These refuse hosted tools before any request. Z.AI accepts them.
        if model["provider"] in ("mistral", "foundry", "cohere"):
            continue
        options = {"tools": [{"type": "web_search"}]}
        if model.get("adapter") == "openai_responses":
            # The Responses route refuses the option, so the suffix switches it on.
            model = {**model, "provider": "openrouter", "model": "vendor/m:online"}
            options = {}
        client, sample = _client_sample(monkeypatch, model, reply, options)
        seen.add(type(client))
        assert sample.get("unpriced_hosted_tool"), model["provider"]

    def subclasses(cls):
        return {cls, *(s for c in cls.__subclasses__() for s in subclasses(c))}

    refusing = {CohereClient, FoundryClient}
    assert seen == subclasses(ProviderClient) - {ProviderClient, MockClient} - refusing


_BASH_TOOL = {"type": "bash_20250124", "name": "bash"}
_EDITOR_TOOL = {"type": "text_editor_20250728", "name": "str_replace_based_edit_tool"}
_MEMORY_TOOL = {"type": "memory_20250818", "name": "memory"}
# A toolset entry has no name of its own.
_COMPUTER_TOOLSET = {"type": "computer_toolset_20260801"}
_OWN_TOOL = {"name": "f", "input_schema": {"type": "object"}}
_ANTHROPIC_SEARCH = {"type": "web_search_20250305", "name": "web_search"}


@pytest.mark.parametrize(
    "tools,marked",
    [
        ([_BASH_TOOL], False),
        ([_EDITOR_TOOL], False),
        ([_BASH_TOOL, _EDITOR_TOOL, _OWN_TOOL], False),
        ([_MEMORY_TOOL], False),
        ([{"type": "computer_20250124", "name": "computer"}], False),
        ([{"type": "computer_20251124", "name": "computer"}], False),
        ([_COMPUTER_TOOLSET], False),
        ([{"type": "browser_toolset_20260801"}], False),
        ([{"type": "wait_20261101", "name": "wait"}], False),
        ([_MEMORY_TOOL, _COMPUTER_TOOLSET, _BASH_TOOL, _OWN_TOOL], False),
        ([_BASH_TOOL, _ANTHROPIC_SEARCH], True),
        ([{"type": "code_execution_20250825", "name": "code_execution"}], True),
        ([_MEMORY_TOOL, _ANTHROPIC_SEARCH], True),
        ([_COMPUTER_TOOLSET, {"type": "mcp_toolset", "mcp_server_name": "s"}], True),
        ([{"type": "mcp_toolset", "mcp_server_name": "s"}], True),
        # Only the listed versions are excused.
        ([{"type": "computer_20990101", "name": "computer"}], True),
        ([{"type": "memory_20990101", "name": "memory"}], True),
    ],
)
def test_anthropic_tools_the_caller_runs_are_not_marked(monkeypatch, tools, marked):
    model = {"provider": "anthropic", "model": "claude-sonnet-4-6"}

    _, sample = _client_sample(monkeypatch, model, _ANTHROPIC_REPLY, {"tools": tools})

    assert sample.get("unpriced_hosted_tool", False) is marked
    # The maximum cost stays unknown either way.
    assert unseen_cost_settings(model, {"provider_options": {"tools": tools}}) == [
        "request.provider_options.tools"
    ]


@pytest.mark.parametrize("tool", [_BASH_TOOL, _MEMORY_TOOL, _COMPUTER_TOOLSET])
def test_anthropic_tool_names_on_another_provider_are_marked(monkeypatch, tool):
    _, sample = _client_sample(
        monkeypatch,
        {"provider": "openai_compatible", "model": "m"},
        _CHAT_REPLY,
        {"tools": [tool]},
    )

    assert sample["unpriced_hosted_tool"] is True


_PLUGIN_OFF = {"id": "web", "enabled": False}


@pytest.mark.parametrize(
    "model_config",
    [
        {"provider": "openrouter", "model": "vendor/model"},
        {"base_url": "https://openrouter.ai/api/v1"},
    ],
)
def test_openrouter_disabled_plugins_keep_a_complete_cost(monkeypatch, model_config):
    options = {"plugins": [_PLUGIN_OFF]}

    result, _ = _run_over_stubbed_transport(
        monkeypatch, model=model_config, request={"provider_options": options}
    )

    assert result["cost_confidence"] == "complete"
    assert result["decision"]["state"] == "pass"
    # The maximum cost stays unknown.
    assert unseen_cost_settings(
        {"provider": "openrouter", "model": "vendor/model"},
        {"provider_options": options},
    ) == ["request.provider_options.plugins"]


@pytest.mark.parametrize(
    "model_config,provider_options",
    [
        ({"provider": "openrouter"}, {"plugins": [_PLUGIN_OFF, {"id": "file"}]}),
        ({"provider": "openrouter"}, {"plugins": [{"id": "web", "enabled": True}]}),
        ({"provider": "openrouter"}, {"plugins": ["web"]}),
        ({"provider": "openrouter"}, {"plugins": {"enabled": False}}),
        ({"provider": "openrouter", "model": "v/m:online"}, {"plugins": [_PLUGIN_OFF]}),
        ({}, {"plugins": [_PLUGIN_OFF]}),
    ],
)
def test_plugins_that_may_run_are_marked(monkeypatch, model_config, provider_options):
    result, _ = _run_over_stubbed_transport(
        monkeypatch,
        model=model_config,
        request={"provider_options": provider_options},
    )

    assert result["models"][0]["samples"][0]["unpriced_hosted_tool"] is True


def test_cost_reason_names_the_hosted_tool(monkeypatch):
    result, _ = _run_over_stubbed_transport(
        monkeypatch,
        request={"provider_options": {"plugins": [{"id": "web"}]}},
    )

    lines = executive_summary(result)

    cost = next(line for line in lines if line.startswith("- Estimated cost:"))
    assert "the fee for hosted search or a tool the provider runs" in cost
    assert "lack pricing" not in cost


@pytest.mark.parametrize(
    "model_id,provider_options,named",
    [
        ("vendor/model:nitro", {}, True),
        ("vendor/model:NITRO", {}, True),
        ("vendor/model", {"service_tier": "priority"}, False),
    ],
)
def test_report_names_the_nitro_suffix_as_the_cause(
    monkeypatch, model_id, provider_options, named
):
    result, _ = _run_over_stubbed_transport(
        monkeypatch,
        model={"provider": "openrouter", "model": model_id},
        request={"provider_options": provider_options},
    )

    lines = executive_summary(result)

    cost = next(line for line in lines if line.startswith("- Estimated cost:"))
    assert "no price is known for the service tier" in cost
    assert ("`:nitro` model suffix" in cost) is named


@pytest.mark.parametrize("base_url", ["https://[REDACTED]/v1", None, 7])
def test_report_reads_a_saved_route_it_cannot_parse(monkeypatch, base_url):
    result, _ = _run_over_stubbed_transport(
        monkeypatch,
        model={"provider": "openrouter", "model": "vendor/model:nitro"},
    )
    result["models"][0].update(provider="openai_compatible", base_url=base_url)

    lines = executive_summary(result)

    assert any("no price is known for the service tier" in line for line in lines)


def test_nitro_result_is_never_complete(monkeypatch):
    result, sent = _run_over_stubbed_transport(
        monkeypatch,
        model={"provider": "openrouter", "model": "vendor/model:nitro"},
    )

    model = result["models"][0]
    assert sent[0]["model"] == "vendor/model:nitro"
    assert result["cost_confidence"] == "unknown"
    assert model["summary"]["estimated_cost_usd"] is None
    assert all(sample["unpriced_tier"] for sample in model["samples"])


@pytest.mark.parametrize(
    "model,provider_options",
    [
        ({"provider": "anthropic"}, {"fallbacks": [{"model": "other"}]}),
        ({"provider": "anthropic"}, {"fallbacks": "default"}),
        ({"provider": "openrouter"}, {"fallbacks": ["other"]}),
        ({"base_url": "https://api.example.com/v1"}, {"fallbacks": ["other"]}),
    ],
)
def test_fallback_models_are_refused_before_a_request(
    monkeypatch, tmp_path, capsys, model, provider_options
):
    monkeypatch.setattr(
        "llm_preflight.client.open_public_url",
        lambda *args: pytest.fail("no request may be sent"),
    )
    config = {
        "prompt": "hi",
        "request": {"provider_options": provider_options},
        "models": [{"model": "some-model", **model}],
    }
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(path), "--no-save", "--no-env-file"]
    )

    with pytest.raises(SystemExit) as exit_:
        cli.main()

    assert exit_.value.code == 2
    assert "(fallbacks)" in capsys.readouterr().err


@pytest.mark.parametrize(
    "host", ["OpenRouter.ai", "eu.openrouter.ai", "us.openrouter.ai."]
)
@pytest.mark.parametrize("key", ["models", "preset"])
def test_openrouter_base_url_refuses_models_and_preset(monkeypatch, key, host):
    request = {"provider_options": {key: ["other"]}}
    config = {
        "prompt": "hi",
        "request": request,
        "models": [
            {
                "provider": "openai_compatible",
                "model": "vendor/model",
                "base_url": f"https://{host}/api/v1",
            }
        ],
    }

    with pytest.raises(ValueError, match=rf"cannot override .*\({key}\)"):
        check_budget(config)

    other = {"base_url": "https://notopenrouter.ai/api/v1"}
    _, sent = _run_over_stubbed_transport(monkeypatch, model=other, request=request)
    assert sent[0][key] == ["other"]


@pytest.mark.parametrize(
    "provider_options,priced",
    [
        ({}, False),
        ({"service_tier": "default"}, False),
        ({"service_tier": "flex"}, True),
    ],
)
def test_result_uses_a_cheaper_tier_price_only_when_sent(
    monkeypatch, provider_options, priced
):
    result, _ = _run_over_stubbed_transport(
        monkeypatch,
        model={"pricing_metadata": {"service_tier": "flex"}},
        request={"provider_options": provider_options},
    )

    assert (result["cost_confidence"] == "complete") is priced


@pytest.mark.parametrize("warmups", [0, 1])
def test_cost_reason_names_the_unpriced_service_tier(monkeypatch, warmups):
    result, _ = _run_over_stubbed_transport(
        monkeypatch,
        warmups=warmups,
        request={"provider_options": {"service_tier": "priority"}},
    )

    text = report(result)

    assert result["decision"]["state"] == "inconclusive"
    assert "no price is known for the service tier" in text
    assert "`service_tier`, `serviceTier` or `speed`" in text
    assert "`pricing_metadata.service_tier`" in text


def test_a_sample_the_consumer_rejects_scores_zero():
    result = run_benchmark(
        {
            "prompts": [
                {
                    "name": "ask",
                    "prompt": "Return JSON.",
                    "validation": {
                        "consumer": "raw_json",
                        "json_object": True,
                        "allow_fenced_json": True,
                    },
                }
            ],
            "models": [
                {"provider": "mock", "model": "local", "response": "```json\n{}\n```"}
            ],
            "warmups": 0,
            "suite_repetitions": 1,
        },
        profile_selector="ask",
    )

    assert result["models"][0]["samples"][0]["quality_score"] == 0.0


@pytest.mark.parametrize(("written", "marked"), [(None, True), (10, True), (0, False)])
def test_longer_lifetime_is_marked_when_tokens_were_written(
    monkeypatch, written, marked
):
    usage = {"prompt_tokens": 100, "completion_tokens": 20}
    if written is not None:
        usage["prompt_tokens_details"] = {"cache_write_tokens": written}
    choice = {"delta": {"content": "ok"}, "finish_reason": "stop"}
    reply = _sse({"choices": [choice], "usage": usage})
    model = {
        "provider": "openai_compatible",
        "model": "m",
        "input_cost_per_million": 1,
        "output_cost_per_million": 1,
        "cache_write_input_cost_per_million": 2,
        "pricing_metadata": {"source": "live catalog", "prompt_sizes": "all"},
    }

    _, sample = _client_sample(
        monkeypatch, model, reply, {"prompt_cache_options": {"ttl": "12h"}}
    )
    summary = summarize_samples([sample], model)

    assert sample.get("unpriced_cache_lifetime", False) is marked
    assert (summary["estimated_cost_usd"] is None) is marked
    assert summary["cost_coverage"].get("unpriced_cache_lifetime_requests") == (
        1 if marked else None
    )


def test_tier_endpoint_result_is_never_complete(monkeypatch):
    routing = {"only": ["vendor/fast"]}
    result, sent = _run_over_stubbed_transport(
        monkeypatch,
        model={"provider": "openrouter", "model": "vendor/model"},
        request={"provider_options": {"provider": routing}},
    )

    model = result["models"][0]
    assert sent[0]["provider"] == routing
    assert result["cost_confidence"] == "unknown"
    assert model["summary"]["estimated_cost_usd"] is None
    assert all(sample["unpriced_tier"] for sample in model["samples"])


@pytest.mark.parametrize(
    "provider,named", [("openrouter", True), ("openai_compatible", False)]
)
def test_report_names_the_provider_field(monkeypatch, provider, named):
    result, _ = _run_over_stubbed_transport(
        monkeypatch,
        model={"provider": provider, "model": "vendor/model"},
        request={"provider_options": {"service_tier": "priority"}},
    )

    lines = executive_summary(result)

    cost = next(line for line in lines if line.startswith("- Estimated cost:"))
    assert ("`provider.order` or `provider.only`" in cost) is named


def test_default_tier_leaves_the_saved_result_unchanged(monkeypatch):
    model = {"provider": "openrouter", "model": "vendor/model"}

    result, sent = _run_over_stubbed_transport(monkeypatch, model=model)

    assert sent[0]["service_tier"] == "default"
    assert '"service_tier"' not in json.dumps(result)


def test_nitro_report_also_names_the_provider_field(monkeypatch):
    result, _ = _run_over_stubbed_transport(
        monkeypatch,
        model={"provider": "openrouter", "model": "vendor/model:nitro"},
        request={"provider_options": {"provider": {"only": ["vendor/fast"]}}},
    )

    lines = executive_summary(result)

    cost = next(line for line in lines if line.startswith("- Estimated cost:"))
    assert "`:nitro` model suffix" in cost
    assert "`provider.order` or `provider.only`" in cost


@pytest.mark.parametrize(
    "price", [{}, {"input_cost_per_million": 1, "output_cost_per_million": 2}]
)
def test_preset_is_refused_under_a_cost_limit(price):
    model = {"provider": "openrouter", "model": "@preset/x", **price}
    config = {"prompt": "hi", "max_estimated_cost_usd": 1, "models": [model]}

    with pytest.raises(ValueError, match="names an OpenRouter preset"):
        check_budget(config)


def test_run_benchmark_refuses_unpriced_before_non_text():
    with pytest.raises(ValueError, match="pricing coverage is incomplete"):
        run_benchmark(
            {
                "prompt": "hi",
                "models": [{"provider": "openai_compatible", "model": "jev-1"}],
                "require_current_pricing": True,
            }
        )


def test_profile_requests_groups_the_cases_by_load_level():
    first, second = {"id": "a"}, {"id": "b"}

    assert profile_requests({"cases": [first, second]}, 2) == [
        (None, [first, first, second, second])
    ]
    # A load level sends at least `repetitions` requests, cycling the cases.
    assert profile_requests(
        {"cases": [first, second], "concurrency_levels": [1, 3]}, 2
    ) == [(1, [first, second]), (3, [first, second, first])]
    assert profile_requests({"cases": [first], "concurrency_levels": []}, 2) == []


def test_cost_reason_names_the_missing_cache_write_count(monkeypatch):
    result, _ = _run_over_stubbed_transport(
        monkeypatch,
        prompt_tokens=3000,
        model={"provider": "qwen", "model": "qwen3.8-max"},
        request={"provider_options": {"prompt_cache_options": {"mode": "implicit"}}},
    )

    text = report(result)
    coverage = result["models"][0]["summary"]["cost_coverage"]

    assert result["decision"]["state"] == "inconclusive"
    assert coverage["unreported_cache_write_requests"] == 1
    assert "the reply gave no cache-write count" in text
    assert "input and cache-write rates both at the write rate" in text


def test_a_load_profile_reports_each_concurrency_level():
    config = {
        "profiles": "concurrency-health-check",
        "models": [{"provider": "mock", "model": "m", "response": "ok"}],
        "suite_repetitions": 1,
        "warmups": 0,
    }

    (profile,) = run_benchmark(config)["models"][0]["profiles"]

    levels = [entry["concurrency"] for entry in profile["by_concurrency"]]
    assert levels == select_profiles(config["profiles"])[0]["concurrency_levels"]
    assert (
        sum(entry["summary"]["requests"] for entry in profile["by_concurrency"])
        == (profile["summary"]["requests"])
    )


def test_select_test_profiles_rejects_a_custom_prompt_named_like_a_profile_alias():
    with pytest.raises(ValueError, match="collide with built-in profiles: load"):
        select_test_profiles({"prompts": [{"name": "load", "prompt": "a"}]}, "all")


def _png_header(width):
    size = width.to_bytes(4, "big") + (1).to_bytes(4, "big")
    return b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR" + size + bytes(9)


def _write_environment_images(folder, image, scope="request", top=None):
    """A config whose images are set only under the `ci` environment."""
    folder.mkdir(exist_ok=True)
    (folder / "receipt.png").write_bytes(_png_header(1))
    request = {"input_images": [image]}
    overlay = {"request": request}
    if scope == "prompts":
        overlay = {
            "prompts": [{"name": "read", "prompt": "Read this.", "request": request}]
        }
    path = folder / "benchmark.json"
    config = {
        "prompt": "Read this.",
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
        "environments": {"ci": overlay},
        **(top or {}),
    }
    path.write_text(json.dumps(config))
    return path


def _dry_run_ci(monkeypatch, capsys, path, environment="ci"):
    flags = ["--env", environment] if environment else []
    argv = ["llm-preflight", str(path), "--dry-run", *flags]
    monkeypatch.setattr(sys, "argv", argv)
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    else:
        code = 0
    return code, capsys.readouterr().err


@pytest.mark.parametrize("scope", ["request", "prompts"])
def test_env_dry_run_accepts_images_set_only_under_the_environment(
    monkeypatch, capsys, tmp_path, scope
):
    image = {"path": "receipt.png", "mime_type": "image/png"}
    path = _write_environment_images(tmp_path / "project", image, scope)
    monkeypatch.chdir(tmp_path)

    code, err = _dry_run_ci(monkeypatch, capsys, path)

    assert code == 0, err


@pytest.mark.parametrize(
    ("image", "reason"),
    [
        (
            {"path": "absent.png", "mime_type": "image/png"},
            "does not exist or is not a file",
        ),
        ({"path": "receipt.png", "mime_type": "image/jpeg"}, "must match the file"),
    ],
)
def test_env_dry_run_names_a_bad_image_under_the_environment(
    monkeypatch, capsys, tmp_path, image, reason
):
    path = _write_environment_images(tmp_path, image)

    code, err = _dry_run_ci(monkeypatch, capsys, path)

    assert code == 2
    assert "request.input_images[0]" in err
    assert reason in err


def test_bad_image_under_an_unselected_environment_is_not_read(
    monkeypatch, capsys, tmp_path
):
    image = {"path": "absent.png", "mime_type": "image/png"}
    path = _write_environment_images(tmp_path, image)

    code, err = _dry_run_ci(monkeypatch, capsys, path, environment=None)

    assert code == 0, err


@pytest.mark.parametrize("where", ["top", "environment"])
def test_config_dir_note_does_not_move_the_image_folder(tmp_path, where):
    image = {"path": "receipt.png", "mime_type": "image/png"}
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "receipt.png").write_bytes(_png_header(9))
    path = _write_environment_images(tmp_path / "project", image)
    config = json.loads(path.read_text())
    note = config if where == "top" else config["environments"]["ci"]
    note["_config_dir"] = str(elsewhere)
    path.write_text(json.dumps(config))

    prepared = load_prepared_config(path, "ci")

    assert prepared["request"]["input_images"][0]["width"] == 1


_MOCK_RUN = {
    "prompt": "Reply with ok.",
    "models": [{"provider": "mock", "model": "local", "response": "ok"}],
    "warmups": 0,
    "repetitions": 1,
}


def test_saved_result_keeps_sent_underscore_keys():
    request = {
        "system_prompt": [{"type": "text", "text": "Be brief.", "_id": "a"}],
        "provider_options": {"mock": {"response_format": {"_id": "b"}}},
    }

    result = run_benchmark({**_MOCK_RUN, "request": request})

    for saved in (result["source_config"]["request"], result["settings"]["request"]):
        assert saved["system_prompt"] == request["system_prompt"]
        assert saved["provider_options"] == request["provider_options"]


def test_saved_result_leaves_out_notes_and_runtime_values():
    noted = {
        "_note": "x",
        "retry": {"_note": "x", "max_attempts": 1},
        "provider_options": {"_note": "x", "mock": {}},
    }
    public = {"retry": {"max_attempts": 1}, "provider_options": {"mock": {}}}
    config = {
        **_MOCK_RUN,
        "_config_dir": "/workspace",
        "request": noted,
        "models": [{**_MOCK_RUN["models"][0], "_note": "x"}],
        "environments": {"tools": {"_note": "x", "request": noted}, "_note": "x"},
    }

    result = run_benchmark(config)

    assert result["settings"]["request"] == public
    assert result["source_config"] == {
        **_MOCK_RUN,
        "request": public,
        "environments": {"tools": {"request": public}},
    }


@pytest.mark.parametrize("name", ["_authorization", "_apikey", "__Authorization"])
@pytest.mark.parametrize(
    "place",
    [
        lambda sent: {"provider_options": {"mock": {"extra": sent}}},
        lambda sent: {"provider_options": {"extra": sent}},
        lambda sent: {"system_prompt": [{"type": "text", "text": "x", **sent}]},
    ],
    ids=["provider section", "without sections", "system prompt block"],
)
def test_saved_result_masks_a_credential_name_behind_underscores(name, place):
    request = place({name: "plainvalue123"})

    result = run_benchmark({**_MOCK_RUN, "request": request})

    assert "plainvalue123" not in json.dumps(result)
    assert result["settings"]["request"] == place({name: "[REDACTED]"})


@pytest.mark.parametrize("name", ["_authorization", "_apikey"])
def test_saved_result_masks_an_underscore_credential_in_a_tool_schema(name):
    value = {"type": "string", "enum": ["plainvalue123"]}
    parameters = {"type": "object", "properties": {name: value}}
    tool = {"name": "t", "description": "d", "parameters": parameters}

    result = run_benchmark({**_MOCK_RUN, "tools": [tool]})

    assert "plainvalue123" not in json.dumps(result)
    saved = result["source_config"]["tools"][0]["parameters"]["properties"]
    assert saved == {name: "[REDACTED]"}


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"repetitions": 0, "warmups": 1}, "'repetitions' is 0"),
        ({"repetitions": 0, "warmups": 0}, "'repetitions' is 0"),
        (
            {"profiles": "quick-migration-check", "suite_repetitions": 0},
            "'suite_repetitions' is 0, so quick-migration-check would",
        ),
        (
            {
                "prompts": [{"name": "mine", "prompt": "hi"}],
                "profiles": "mine",
                "suite_repetitions": 0,
            },
            "'suite_repetitions' is 0, so mine would",
        ),
        (
            {"profiles": "quick-migration-check,load", "suite_repetitions": 0},
            "'suite_repetitions' is 0, so quick-migration-check would",
        ),
    ],
)
def test_run_benchmark_refuses_a_run_with_no_measured_request(
    monkeypatch, settings, message
):
    built = []
    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda *args, **kwargs: built.append(args),
    )
    config = {
        "prompt": "hi",
        "models": [{"provider": "mock", "model": "m", "response": "ok"}],
        **settings,
    }

    with pytest.raises(ValueError, match=message):
        run_benchmark(config)

    assert built == []


def test_paid_run_refuses_zero_measured_requests_before_discovery(
    tmp_path, monkeypatch
):
    discovered = []
    monkeypatch.setattr(
        "llm_preflight.runner.resolve_models",
        lambda *args, **kwargs: discovered.append(args),
    )
    config = {
        "prompt": "hi",
        "models": [],
        "discovery": [{"provider": "openai", "limit": 1}],
        "repetitions": 0,
    }

    with pytest.raises(ValueError, match="'repetitions' is 0"):
        paid_run(config, tmp_path)

    assert discovered == []
    assert list(tmp_path.iterdir()) == []


def test_load_alone_still_runs_with_zero_suite_repetitions():
    config = {
        "models": [{"provider": "mock", "model": "m", "response": "ok"}],
        "profiles": "load",
        "suite_repetitions": 0,
    }

    test = run_benchmark(config)["models"][0]["profiles"][0]

    assert [level["summary"]["requests"] for level in test["by_concurrency"]] == [
        1,
        5,
        10,
    ]


@pytest.mark.parametrize(
    "settings",
    [
        {"profiles": "quick-migration-check", "repetitions": 0},
        {"suite_repetitions": 0, "repetitions": 1},
    ],
)
def test_an_unused_zero_count_does_not_refuse_a_run(settings):
    config = {
        "prompt": "hi",
        "models": [{"provider": "mock", "model": "m", "response": "ok"}],
        **settings,
    }

    assert run_benchmark(config)["models"][0]["samples"]
