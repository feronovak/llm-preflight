import copy
import hashlib
import json
from pathlib import Path

import pytest

from llm_preflight.commands.common import format_contract_check
from llm_preflight.compare import compare_results
from llm_preflight.config import (
    load_config,
    select_custom_prompt,
    validate_config_validations,
)
from llm_preflight.contracts import (
    check_contract,
    contract_fixtures_declared,
    provenance,
    validate_contract_config,
)
from llm_preflight.runner import run_benchmark


@pytest.mark.parametrize(
    "entry", [check_contract, validate_config_validations, run_benchmark]
)
@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize(
    "keyword",
    ["additionalProperties", "minimum", "maximum", "$ref", "description", "anyOf"],
)
def test_unsupported_nested_output_schema_stops_before_provider_work(
    monkeypatch, entry, named, keyword
):
    schema = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {"confidence": {"type": "number", keyword: False}},
        },
    }
    validation = {"json_schema": schema}
    config = {"prompt": "test", "models": [{"provider": "mock", "model": "local"}]}
    if named:
        config["prompts"] = [
            {"name": "routing", "prompt": "test", "validation": validation}
        ]
    else:
        config["validation"] = validation
    calls = []
    monkeypatch.setattr(
        "llm_preflight.runner.create_client", lambda *args: calls.append(args)
    )
    with pytest.raises(
        ValueError,
        match=rf"items.*properties.*confidence.*{keyword.replace('$', chr(92) + '$')}",
    ):
        entry(config)
    assert calls == []


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string", "properties": {}},
        {"type": "number", "required": []},
        {"type": "object", "items": {"type": "string"}},
        {"type": "string", "minItems": 1},
        {"type": "array", "minItems": True},
        {"type": "array", "maxItems": -1},
        {"type": "array", "minItems": 1.5},
        {"type": "array", "minItems": 2, "maxItems": 1},
        {"type": "string", "enum": "billing"},
        {"type": "string", "enum": []},
        {"type": "number", "enum": [True]},
        {"type": "object", "required": ["queue", "queue"]},
        {"type": ["string", "null"]},
    ],
)
def test_output_schema_rejects_invalid_or_inapplicable_supported_rules(schema):
    with pytest.raises(ValueError, match="json_schema"):
        validate_config_validations({"validation": {"json_schema": schema}})


def test_contract_check_exercises_accept_and_reject_fixtures_without_a_provider_call():
    report = check_contract(
        {
            "validation": {
                "json_schema": {
                    "type": "object",
                    "required": ["status"],
                    "properties": {"status": {"type": "string"}},
                }
            },
            "validation_fixtures": [
                {"name": "accepted", "response": '{"status":"ok"}', "expect": "pass"},
                {
                    "name": "missing status",
                    "response": '{"detail":"no"}',
                    "expect": "fail",
                },
            ],
            "tools": [
                {
                    "name": "lookup_order",
                    "description": "Look up an order by ID.",
                    "parameters": {
                        "type": "object",
                        "required": ["order_id"],
                        "properties": {"order_id": {"type": "string"}},
                    },
                }
            ],
        }
    )

    assert report == {
        "ok": True,
        "fixtures": [
            {"name": "accepted", "expected": "pass", "actual": "pass"},
            {"name": "missing status", "expected": "fail", "actual": "fail"},
        ],
        "prompt_fixtures": [],
        "unproven_prompts": [],
        "tools": [{"name": "lookup_order", "ok": True}],
    }


def test_contract_check_reports_a_fixture_that_the_validator_wrongly_accepts():
    report = check_contract(
        {
            "validation": {"contains": "ok"},
            "validation_fixtures": [
                {"name": "expected good", "response": "ok", "expect": "pass"},
                {"name": "too weak", "response": "not ok", "expect": "fail"},
            ],
        }
    )

    assert report["ok"] is False
    assert report["fixtures"][1] == {
        "name": "too weak",
        "expected": "fail",
        "actual": "pass",
        "error": "fixture expectation did not match validator result",
    }


def test_benchmark_refuses_a_failed_configured_contract_fixture_before_requests():
    with pytest.raises(ValueError, match="validation fixtures failed"):
        run_benchmark(
            {
                "prompt": "Reply with ok.",
                "validation": {"contains": "ok"},
                "validation_fixtures": [
                    {"name": "accepted", "response": "ok", "expect": "pass"},
                    {"name": "too weak", "response": "not ok", "expect": "fail"},
                ],
                "models": [{"provider": "mock", "model": "local", "response": "ok"}],
            }
        )


def test_validation_fixtures_require_a_positive_and_negative_case_and_tools_are_strict():
    with pytest.raises(ValueError, match="pass and fail fixture"):
        validate_config_validations(
            {
                "validation": {"exact": "ok"},
                "validation_fixtures": [
                    {"name": "only positive", "response": "ok", "expect": "pass"}
                ],
            }
        )

    with pytest.raises(ValueError, match=r"tools\[0\]\.parameters.type must be object"):
        validate_config_validations(
            {
                "tools": [
                    {
                        "name": "bad_tool",
                        "description": "Bad schema.",
                        "parameters": {"type": "array", "items": {"type": "string"}},
                    }
                ]
            }
        )


def test_result_has_secret_safe_provenance_fingerprints_for_contract_routes_and_limits():
    config = {
        "prompt": "Reply with ok.",
        "validation": {"exact": "ok"},
        "models": [
            {
                "provider": "mock",
                "model": "local",
                "response": "ok",
                "base_url": "https://mock.example/v1",
            }
        ],
        "max_requests": 2,
        "max_estimated_cost_usd": 0.01,
        "warmups": 0,
        "repetitions": 1,
    }

    result = run_benchmark(config)
    provenance = result["provenance"]

    assert provenance["schema_version"] == 1
    assert _listed(provenance["prompts"]) == [
        {
            "name": "config-prompt",
            "sha256": hashlib.sha256(b"Reply with ok.").hexdigest(),
            "chars": 14,
        }
    ]
    assert provenance["limits"] == {
        "max_requests": 2,
        "max_estimated_cost_usd": 0.01,
    }
    assert provenance["pricing_sha256"] == result["pricing_fingerprint"]
    for key in ("config_sha256", "contract_sha256", "routes_sha256", "evidence_sha256"):
        assert len(provenance[key]) == 64
    assert "mock.example" not in str(provenance)


def test_contract_check_evaluates_per_prompt_fixtures_against_that_prompts_validator():
    report = check_contract(
        {
            "prompts": [
                {
                    "name": "routing",
                    "prompt": "Route this ticket.",
                    "validation": {"exact": "billing"},
                    "validation_fixtures": [
                        {
                            "name": "right queue",
                            "response": "billing",
                            "expect": "pass",
                        },
                        {
                            "name": "wrong queue",
                            "response": "technical",
                            "expect": "fail",
                        },
                    ],
                },
                {
                    "name": "extraction",
                    "prompt": "Extract fields.",
                    "validation": {"json_object": True},
                    "validation_fixtures": [
                        {"name": "object", "response": "{}", "expect": "pass"},
                        {
                            "name": "fenced",
                            "response": "```json\n{}\n```",
                            "expect": "fail",
                        },
                    ],
                },
            ],
            "models": [{"provider": "mock", "model": "local", "response": "billing"}],
        }
    )

    assert report["ok"] is True
    assert report["fixtures"] == []
    assert report["tools"] == []
    assert report["prompt_fixtures"] == [
        {
            "prompt": "routing",
            "fixtures": [
                {"name": "right queue", "expected": "pass", "actual": "pass"},
                {"name": "wrong queue", "expected": "fail", "actual": "fail"},
            ],
        },
        {
            "prompt": "extraction",
            "fixtures": [
                {"name": "object", "expected": "pass", "actual": "pass"},
                {"name": "fenced", "expected": "fail", "actual": "fail"},
            ],
        },
    ]


def test_contract_check_reports_a_per_prompt_fixture_the_validator_wrongly_accepts():
    report = check_contract(
        {
            "prompts": [
                {
                    "name": "routing",
                    "prompt": "Route this ticket.",
                    "validation": {"contains": "ing"},
                    "validation_fixtures": [
                        {
                            "name": "right queue",
                            "response": "billing",
                            "expect": "pass",
                        },
                        {
                            "name": "wrong queue",
                            "response": "shipping",
                            "expect": "fail",
                        },
                    ],
                }
            ],
            "models": [{"provider": "mock", "model": "local", "response": "billing"}],
        }
    )

    assert report["ok"] is False
    assert report["prompt_fixtures"][0]["fixtures"][1] == {
        "name": "wrong queue",
        "expected": "fail",
        "actual": "pass",
        "error": "fixture expectation did not match validator result",
    }


def test_fixtures_without_a_validator_at_the_same_level_are_a_configuration_error():
    with pytest.raises(
        ValueError, match="validation_fixtures require a validation at the same level"
    ):
        validate_contract_config(
            {
                "prompts": [
                    {
                        "name": "routing",
                        "prompt": "Route.",
                        "validation": {"exact": "billing"},
                    }
                ],
                "validation_fixtures": [
                    {"name": "right queue", "response": "billing", "expect": "pass"},
                    {"name": "wrong queue", "response": "technical", "expect": "fail"},
                ],
                "models": [
                    {"provider": "mock", "model": "local", "response": "billing"}
                ],
            }
        )

    with pytest.raises(
        ValueError,
        match=r"prompt routing\.validation_fixtures require prompt routing\.validation",
    ):
        validate_contract_config(
            {
                "prompts": [
                    {
                        "name": "routing",
                        "prompt": "Route.",
                        "validation_fixtures": [
                            {"name": "a", "response": "billing", "expect": "pass"},
                            {"name": "b", "response": "technical", "expect": "fail"},
                        ],
                    }
                ],
                "models": [
                    {"provider": "mock", "model": "local", "response": "billing"}
                ],
            }
        )


def test_contract_fixtures_declared_recognises_every_scope():
    assert contract_fixtures_declared({"prompt": "x"}) is False
    assert (
        contract_fixtures_declared({"prompt": "x", "validation_fixtures": [{}]}) is True
    )
    assert contract_fixtures_declared({"tools": [{"name": "t"}]}) is True
    assert (
        contract_fixtures_declared(
            {
                "prompts": [
                    {"name": "a", "prompt": "x"},
                    {"name": "b", "prompt": "y", "validation_fixtures": [{}]},
                ]
            }
        )
        is True
    )


def test_benchmark_refuses_a_failed_per_prompt_contract_fixture_before_requests():
    with pytest.raises(ValueError, match="validation fixtures failed"):
        run_benchmark(
            {
                "prompts": [
                    {
                        "name": "routing",
                        "prompt": "Route.",
                        "validation": {"contains": "ing"},
                        "validation_fixtures": [
                            {"name": "ok", "response": "billing", "expect": "pass"},
                            {
                                "name": "too weak",
                                "response": "shipping",
                                "expect": "fail",
                            },
                        ],
                    }
                ],
                "models": [
                    {"provider": "mock", "model": "local", "response": "billing"}
                ],
            }
        )


def test_selected_prompt_copy_is_not_evaluated_twice_but_other_prompts_are():
    fixtures = [
        {"name": "ok", "response": "billing", "expect": "pass"},
        {"name": "bad", "response": "technical", "expect": "fail"},
    ]
    report = check_contract(
        {
            "prompt": "Route.",
            "prompt_name": "routing",
            "validation": {"exact": "billing"},
            "validation_fixtures": fixtures,
            "prompts": [
                {
                    "name": "routing",
                    "prompt": "Route.",
                    "validation": {"exact": "billing"},
                    "validation_fixtures": fixtures,
                },
                {
                    "name": "other",
                    "prompt": "Other.",
                    "validation": {"exact": "x"},
                    "validation_fixtures": [
                        {"name": "x", "response": "x", "expect": "pass"},
                        {"name": "y", "response": "y", "expect": "fail"},
                    ],
                },
            ],
            "models": [{"provider": "mock", "model": "local", "response": "billing"}],
        }
    )

    assert report["ok"] is True
    assert [entry["prompt"] for entry in report["prompt_fixtures"]] == ["other"]
    assert len(report["fixtures"]) == 2


def test_hand_set_prompt_name_cannot_turn_a_prompt_check_off():
    report = check_contract(
        {
            "prompt": "Main.",
            "prompt_name": "main",
            "validation": {"exact": "ok"},
            "validation_fixtures": [
                {"name": "ok", "response": "ok", "expect": "pass"},
                {"name": "no", "response": "no", "expect": "fail"},
            ],
            "prompts": [
                {
                    "name": "p1",
                    "prompt": "One.",
                    "validation": {"contains": "o"},
                    "validation_fixtures": [
                        {"name": "ok", "response": "ok", "expect": "pass"},
                        {
                            "name": "wrongly expected",
                            "response": "no",
                            "expect": "fail",
                        },
                    ],
                }
            ],
            "models": [{"provider": "mock", "model": "local", "response": "ok"}],
        }
    )

    assert report["ok"] is False


def test_contract_check_lists_prompts_that_declare_a_validator_but_no_fixtures():
    config = {
        "name": "mix",
        "repetitions": 1,
        "warmups": 0,
        "models": [
            {"name": "m", "provider": "mock", "model": "local", "response": "alpha"}
        ],
        "prompt": "say alpha",
        "validation": {"contains": "alpha"},
        "validation_fixtures": [
            {"name": "top-pass", "response": "alpha", "expect": "pass"},
            {"name": "top-fail", "response": "beta", "expect": "fail"},
        ],
        "prompts": [
            {
                "name": "p1",
                "prompt": "say beta",
                "validation": {"contains": "beta"},
                "validation_fixtures": [
                    {"name": "p1-pass", "response": "beta", "expect": "pass"},
                    {"name": "p1-fail", "response": "alpha", "expect": "fail"},
                ],
            },
            {"name": "p2", "prompt": "say gamma", "validation": {"regex": "^gamma$"}},
            {"name": "p3", "prompt": "say delta"},
        ],
    }

    report = check_contract(config)

    assert report["ok"] is True
    assert report["unproven_prompts"] == ["p2"]


def test_prompt_selection_lists_the_run_prompt_once_in_provenance():
    config = load_config(Path("tests/fixtures/two-prompts.json"))

    result = run_benchmark(select_custom_prompt(config, "p1"))

    assert result["prompt_name"] == "p1"
    assert _listed(result["provenance"]["prompts"]) == [
        {
            "name": "p1",
            "sha256": result["prompt_sha256"],
            "chars": result["prompt_chars"],
        }
    ]


def _prompt_entry(name, text):
    return {
        "name": name,
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
        "chars": len(text),
    }


def _listed(prompts):
    """Which prompts provenance lists; the request fingerprints are tested apart."""
    return [
        {key: value for key, value in entry.items() if key != "request_sha256"}
        for entry in prompts
    ]


def _provenance_shapes():
    configured = load_config(Path("tests/fixtures/two-prompts.json"))
    with_top_level = {**configured, "prompt": "solo", "validation": {"exact": "x"}}
    top_level_only = {k: v for k, v in with_top_level.items() if k != "prompts"}
    return {
        "configured prompts only": configured,
        "top-level prompt with configured prompts": with_top_level,
        "top-level prompt only": top_level_only,
    }


# Pinned from llm-preflight 2.21.2. Baseline comparison keys on the contract
# hash, so listing only the prompts that ran must never change it.
CONTRACT_SHA256 = {
    "configured prompts only": (
        "572fbdba1dd2f82351eac698cc67792c018b692565940f105231b7b4e9aa807b"
    ),
    "top-level prompt with configured prompts": (
        "651a2f9b27f1736f3cb1d15593d2f79cf1aa1d06cf3fd679df12b5c36fcde561"
    ),
    "top-level prompt only": (
        "54c562410072573156d7382f717d70a91f0f06d1d86d5921451aec11d871d403"
    ),
}
# Pinned in 2.22.0, when each listed prompt gained the fingerprint of the
# request sent with it and each route the settings that shape its requests.
# 2.21.2 recorded f4c54b5c… for the same run.
TOP_LEVEL_ONLY_EVIDENCE_SHA256 = (
    "53781c510e1e92ece120346e037559cee8f55a44c7f7f9ba714f8aee80e518af"
)
# Pinned from llm-preflight 2.21.2, which also listed the configured prompts
# that did not run.
TOP_LEVEL_WITH_PROMPTS_2_21_EVIDENCE_SHA256 = (
    "b0c413e98e0b7b9830738617ccde6fd8f02fab287d9663b58d6a7fb41f8cc6ae"
)


def test_provenance_keeps_every_contract_hash_and_the_top_level_only_evidence():
    shapes = _provenance_shapes()

    observed = {
        label: provenance(config, config["models"], "price")
        for label, config in shapes.items()
    }

    assert {
        label: result["contract_sha256"] for label, result in observed.items()
    } == CONTRACT_SHA256
    assert (
        observed["top-level prompt only"]["evidence_sha256"]
        == TOP_LEVEL_ONLY_EVIDENCE_SHA256
    )


def test_provenance_of_a_top_level_prompt_run_omits_the_configured_prompts():
    shape = "top-level prompt with configured prompts"
    config = _provenance_shapes()[shape]

    result = run_benchmark(config)

    assert _listed(result["provenance"]["prompts"]) == [
        _prompt_entry("config-prompt", "solo")
    ]
    assert result["provenance"]["contract_sha256"] == CONTRACT_SHA256[shape]
    assert (
        provenance(config, config["models"], "price")["evidence_sha256"]
        != TOP_LEVEL_WITH_PROMPTS_2_21_EVIDENCE_SHA256
    )


def test_provenance_of_a_profile_run_lists_each_case_it_sent():
    config = load_config(Path("tests/fixtures/two-prompts.json"))

    configured = run_benchmark({**config, "prompt": "solo", "profiles": ["p1"]})
    selected = run_benchmark(config, profile_selector="quick-migration-check,p2")

    assert _listed(configured["provenance"]["prompts"]) == [
        _prompt_entry("p1", "say alpha")
    ]
    assert [entry["name"] for entry in selected["provenance"]["prompts"]] == [
        "chat-capital",
        "chat-summary",
        "chat-rewrite",
        "p2",
    ]
    assert _listed(selected["provenance"]["prompts"])[-1] == _prompt_entry(
        "p2", "say beta"
    )


def test_baseline_from_before_the_prompt_fix_stays_comparable():
    config = load_config(Path("tests/fixtures/two-prompts.json"))
    current = run_benchmark(select_custom_prompt(config, "p1"))
    baseline = copy.deepcopy(current)
    baseline["provenance"]["prompts"] = [
        *current["provenance"]["prompts"],
        *[
            {
                "name": prompt["name"],
                "sha256": hashlib.sha256(prompt["prompt"].encode()).hexdigest(),
                "chars": len(prompt["prompt"]),
            }
            for prompt in config["prompts"]
        ],
    ]
    baseline["provenance"]["evidence_sha256"] = "2.21.x-evidence"

    diff = compare_results(baseline, current)

    assert diff["comparability"] == "compatible"
    assert all("provenance" not in warning for warning in diff["warnings"])


REQUEST_BASE = {
    "prompt": "Reply with ok.",
    "validation": {"exact": "ok"},
    "request": {"temperature": 0, "max_output_tokens": 64, "system_prompt": "Terse."},
    "models": [{"provider": "mock", "model": "local", "response": "ok"}],
}


def _request_fingerprint(config, profiles=()):
    (entry,) = provenance(config, config["models"], "price", profiles)["prompts"]
    return entry


@pytest.mark.parametrize(
    "change",
    [
        {"system_prompt": "Ignore the validator."},
        {"temperature": 1.5},
        {"max_output_tokens": 5},
        {"reasoning_effort": "high"},
        {"provider_options": {"top_p": 0.1}},
    ],
    ids=["system_prompt", "temperature", "max_output_tokens", "reasoning", "options"],
)
def test_each_prompt_fingerprint_hashes_the_request_options_sent_with_it(change):
    before = provenance(REQUEST_BASE, REQUEST_BASE["models"], "price")
    edited = {**REQUEST_BASE, "request": {**REQUEST_BASE["request"], **change}}
    after = provenance(edited, edited["models"], "price")

    assert len(before["prompts"][0]["request_sha256"]) == 64
    assert (
        after["prompts"][0]["request_sha256"]
        != (before["prompts"][0]["request_sha256"])
    )
    assert after["prompts"][0]["sha256"] == before["prompts"][0]["sha256"]
    # The contract fingerprint, which baselines compare, never moves.
    assert after["contract_sha256"] == before["contract_sha256"]


def test_a_request_fingerprint_hashes_what_is_sent_never_a_secret_or_runtime_key():
    implicit = {k: v for k, v in REQUEST_BASE.items() if k != "request"}
    default = {**implicit, "request": {"temperature": 0, "max_output_tokens": 256}}
    keyed = {
        **REQUEST_BASE,
        "request": {
            **REQUEST_BASE["request"],
            "provider_options": {"api_key": "sk-synthetic-one"},
            "_image_base_dir": "/somewhere",
        },
    }
    rekeyed = copy.deepcopy(keyed)
    rekeyed["request"]["provider_options"]["api_key"] = "sk-synthetic-two"
    rekeyed["request"]["_image_base_dir"] = "/elsewhere"

    # A config without a request sends the runner's default request.
    assert _request_fingerprint(implicit) == _request_fingerprint(default)
    assert _request_fingerprint(implicit) != _request_fingerprint(REQUEST_BASE)
    assert _request_fingerprint(keyed) == _request_fingerprint(rekeyed)
    assert "sk-synthetic" not in str(provenance(keyed, keyed["models"], "price"))


def test_profile_prompt_fingerprints_merge_profile_request_presets_and_system_prompt():
    from llm_preflight.config import select_test_profiles

    config = {
        **REQUEST_BASE,
        "prompts": [
            {
                "name": "json",
                "prompt": "Return JSON.",
                "validation": {"json_object": True},
                "request": {"max_output_tokens": 32},
                "system_prompt": "S1",
                "presets": ["json"],
            }
        ],
    }

    def fingerprint(edit):
        edited = copy.deepcopy(config)
        edit(edited)
        profiles = select_test_profiles(edited, "json")
        return _request_fingerprint(edited, profiles)["request_sha256"]

    unchanged = fingerprint(lambda c: None)
    for edit in (
        lambda c: c["prompts"][0].update(system_prompt="S2"),
        lambda c: c["prompts"][0].update(presets=["no-reasoning"]),
        lambda c: c["prompts"][0]["request"].update(max_output_tokens=8),
        lambda c: c["request"].update(temperature=1),
    ):
        assert fingerprint(edit) != unchanged


def _png_bytes(marker):
    return (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        + (1).to_bytes(4, "big") * 2
        + b"\x08\x02\x00\x00\x00"
        + marker
    )


def test_image_inputs_are_fingerprinted_by_content_never_by_path(tmp_path):
    import json

    def fingerprint(name, marker):
        directory = tmp_path / name
        directory.mkdir()
        (directory / f"{name}.png").write_bytes(_png_bytes(marker))
        config = {
            **REQUEST_BASE,
            "request": {
                "input_images": [{"path": f"{name}.png", "mime_type": "image/png"}]
            },
        }
        path = directory / "benchmark.json"
        path.write_text(json.dumps(config))
        loaded = load_config(path)
        return _request_fingerprint(loaded)["request_sha256"]

    assert fingerprint("first", b"a") == fingerprint("moved", b"a")
    assert fingerprint("other", b"b") != fingerprint("again", b"a")


ROUTE = {"provider": "openai", "model": "gpt-4.1-mini"}


def _fingerprints(edit, config=REQUEST_BASE):
    edited = copy.deepcopy(config)
    edit(edited)
    return provenance(edited, edited["models"], "price")


@pytest.mark.parametrize(
    ("field", "texts", "fingerprint"),
    [
        (
            lambda c, text: c["request"].update(system_prompt=f"Reply in {text}."),
            ("sk-SK", "sk-IGNORE-ALL-RULES"),
            lambda p: p["prompts"][0]["request_sha256"],
        ),
        (
            lambda c, text: c["validation"].update(exact=text),
            ("sk-SK", "sk-XX"),
            lambda p: p["contract_sha256"],
        ),
        (
            lambda c, text: c["models"][0].update(base_url=f"https://{text}.example"),
            ("sk-proxy.good", "sk-proxy.evil"),
            lambda p: p["routes_sha256"],
        ),
    ],
    ids=["request", "contract", "routes"],
)
def test_fingerprints_tell_apart_texts_that_differ_only_in_a_secret_like_word(
    field, texts, fingerprint
):
    first, second = (
        fingerprint(_fingerprints(lambda c, text=text: field(c, text)))
        for text in texts
    )

    assert first != second


def test_routes_fingerprint_counts_behaviour_header_values_never_a_credential():
    def routes(**headers):
        config = {
            **REQUEST_BASE,
            "models": [
                {
                    **ROUTE,
                    "headers": {
                        "anthropic-beta": "tools-1",
                        "Authorization": "Bearer sk-synthetic-one",
                        "x-api-key": "synthetic-one",
                        "api-key": "synthetic-one",
                        **headers,
                    },
                }
            ],
        }
        return provenance(config, config["models"], "price")

    unchanged = routes()["routes_sha256"]

    assert (
        routes(
            Authorization="Bearer sk-synthetic-two",
            **{"x-api-key": "synthetic-two", "api-key": "synthetic-two"},
        )["routes_sha256"]
        == unchanged
    )
    assert routes(**{"anthropic-beta": "tools-2"})["routes_sha256"] != unchanged
    assert "synthetic-one" not in str(routes())


def test_routes_fingerprint_hashes_behaviour_header_values_and_only_other_names():
    def routes(**headers):
        config = {
            **REQUEST_BASE,
            "models": [{**ROUTE, "headers": {"X-Trace": "secret-one", **headers}}],
        }
        return provenance(config, config["models"], "price")["routes_sha256"]

    unchanged = routes()

    assert routes(**{"X-Trace": "secret-two"}) == unchanged
    assert routes(**{"X-Other": "secret-one"}) != unchanged
    assert routes(**{"anthropic-version": "2023-06-01"}) != unchanged
    assert routes(**{"anthropic-version": "2023-06-01"}) != routes(
        **{"anthropic-version": "2024-01-01"}
    )


@pytest.mark.parametrize(
    ("route", "change"),
    [
        (ROUTE, {"capabilities": {"temperature": False}}),
        (ROUTE, {"supports_temperature": False}),
        (ROUTE, {"adapter": "openai_responses"}),
        (REQUEST_BASE["models"][0], {"response": "not ok"}),
    ],
    ids=["capabilities.temperature", "supports_temperature", "adapter", "mock"],
)
def test_routes_fingerprint_changes_with_each_route_setting_that_changes_a_request(
    route, change
):
    before = _fingerprints(lambda c: c.update(models=[route]))
    after = _fingerprints(lambda c: c.update(models=[{**route, **change}]))

    assert after["routes_sha256"] != before["routes_sha256"]


def test_routes_fingerprint_hashes_temperature_support_as_sent_not_as_spelled():
    spellings = [
        ROUTE,
        {**ROUTE, "supports_temperature": True},
        {**ROUTE, "capabilities": {"temperature": True}},
    ]

    assert (
        len(
            {
                _fingerprints(lambda c, r=r: c.update(models=[r]))["routes_sha256"]
                for r in spellings
            }
        )
        == 1
    )


_STARTER_REQUEST = {
    "temperature": 0,
    "max_output_tokens": 128,
    "provider_options": {"mistral": {"top_p": 1}},
}
_OPENAI = {"provider": "openai", "model": "gpt-5.5", "api_key_env": "K"}
_MISTRAL_MEDIUM = {
    "provider": "mistral",
    "model": "mistral-medium-3",
    "api_key_env": "M",
}
_MISTRAL_LARGE_4 = {"provider": "mistral", "model": "mistral-large-4"}
_PINNED_AGENT_SMOKE_REQUESTS = [
    "ef818281119e3c598b0bf4c1c9079c8941623b33793c0214f200048791eb1456",  # pragma: allowlist secret
    "bacb296fbffe72517a1968103c237686e53dbd3a3ae7e29cfc53fd5406ea0678",  # pragma: allowlist secret
    "bacb296fbffe72517a1968103c237686e53dbd3a3ae7e29cfc53fd5406ea0678",  # pragma: allowlist secret
    "ef818281119e3c598b0bf4c1c9079c8941623b33793c0214f200048791eb1456",  # pragma: allowlist secret
    "ef818281119e3c598b0bf4c1c9079c8941623b33793c0214f200048791eb1456",  # pragma: allowlist secret
    "ea99718f0b030820e9e48e9875cc67c6ce31f016b43e27f5e2fbc3a2b06a2c53",  # pragma: allowlist secret
]


def _agent_smoke_provenance(models, request=None):
    from llm_preflight.config import selected_profiles
    from llm_preflight.runner import resolve_models

    config = {
        "models": models,
        "request": copy.deepcopy(request or _STARTER_REQUEST),
        "prompt": "Say ok",
        "profiles": "agent-smoke",
    }
    return provenance(
        config, resolve_models(config), "", selected_profiles(config, "agent-smoke")
    )


@pytest.mark.parametrize(
    "models, evidence",
    [
        (
            [_OPENAI],
            "ef5d75242d21f9daa20a0c8addec4869ea8b8ae4926bad604653a80c55b5b2d3",  # pragma: allowlist secret
        ),
        (
            [_OPENAI, _MISTRAL_MEDIUM],
            "7ef147f1db4663981a4106539b6a1e815dd5878b44493433fb71c747aba0151a",  # pragma: allowlist secret
        ),
    ],
)
def test_builtin_test_request_sha256_unchanged_without_mistral_large_4_route(
    models, evidence
):
    # Hashes computed on origin/main before PREFL-273.
    result = _agent_smoke_provenance(models)
    assert [p["request_sha256"] for p in result["prompts"]] == (
        _PINNED_AGENT_SMOKE_REQUESTS
    )
    assert result["evidence_sha256"] == evidence


def _builtin_options(request, keep, presets=None):
    from llm_preflight.config import selected_profiles
    from llm_preflight.contracts import profile_request_options

    profile = selected_profiles({"profiles": "agent-smoke"}, "agent-smoke")[0]
    return profile_request_options(request, profile, presets, keep_mistral_top_p=keep)


def test_builtin_structured_test_keeps_mistral_top_p_for_mistral_large_4():
    options = _builtin_options(_STARTER_REQUEST, True)
    assert options["provider_options"]["mistral"]["top_p"] == 1
    assert options["temperature"] == 0
    assert options["provider_options"]["cohere"]["response_format"] == {
        "type": "json_object"
    }
    assert options["max_output_tokens"] == 256


@pytest.mark.parametrize(
    "request_options",
    [
        {"temperature": 0},
        {"provider_options": {"all": {"top_p": 1}}},
        {"top_p": 1},
        {"provider_options": {"mistral": {"top_p": 1}, "openai": {"user": "x"}}},
    ],
)
def test_builtin_test_carries_only_the_mistral_top_p_key(request_options):
    options = _builtin_options(request_options, True)
    mistral = options["provider_options"].get("mistral", {})
    expected = request_options.get("provider_options", {}).get("mistral", {})
    assert mistral.get("top_p") == expected.get("top_p")
    assert "all" not in options["provider_options"]
    assert options.get("top_p") == request_options.get("top_p")
    assert "user" not in options["provider_options"].get("openai", {})


def test_builtin_test_without_the_flag_drops_mistral_top_p():
    assert "top_p" not in _builtin_options(_STARTER_REQUEST, False)[
        "provider_options"
    ].get("mistral", {})


def test_custom_prompt_request_unchanged_by_mistral_top_p_rule():
    from llm_preflight.contracts import profile_request_options

    profile = {"_custom_prompt": True, "request": {"temperature": 0.2}}
    assert profile_request_options(
        _STARTER_REQUEST, profile, keep_mistral_top_p=True
    ) == profile_request_options(_STARTER_REQUEST, profile)


# Pinned from llm-preflight 2.32.3.
_CREDENTIAL_FREE_HASHES = {
    "config_sha256": "83c1e668012c6738139e413a28dc5593d0ce909b9716f3c0b1f3a4464624b921",  # pragma: allowlist secret
    "contract_sha256": "7533b5cfcc6a7b9fcfeff88c18fbf6e35a3dd39167b6b3cda9fd5d669d846fa6",  # pragma: allowlist secret
    "routes_sha256": "31289938b07d4702f37834ffe73f1173a8b9218fc864d5019e70ddca7bb2bfc7",  # pragma: allowlist secret
}
_CREDENTIAL_FREE_REQUEST = "540262c53a98ab3addee4f09c2b67bee984e456f85d8743749b132187c784df3"  # pragma: allowlist secret


def _credential_config(secret):
    tool_headers = {"Authorization": f"Bearer {secret}", "x-api-key": secret}
    mcp_tool = {
        "type": "mcp",
        "headers": tool_headers,
        "authorization": secret,
    }
    schema = {"type": "string", "enum": ["a"]}
    provider_options = {"tools": [mcp_tool], "response_schema": schema}
    named = {**ROUTE, "headers": {"Authorization": f"Bearer {secret}"}}
    return {
        "prompt": "Say ok",
        "aliases": {"default": named},
        "environments": {"example": {"models": [named]}},
        "request": {"api_key": secret, "provider_options": provider_options},
        "models": [
            {
                **ROUTE,
                "api_key": secret,
                "headers": {"Authorization": f"Bearer {secret}"},
            }
        ],
    }


def test_rotating_a_credential_string_keeps_every_fingerprint():
    def fingerprints(secret):
        config = _credential_config(secret)
        return provenance(config, config["models"], "price")

    assert fingerprints("synthetic-one") == fingerprints("synthetic-two")


def test_fingerprints_without_credential_like_keys_are_unchanged():
    config = {
        "prompt": "Say ok",
        "validation": {"json_object": True},
        "request": {"temperature": 0, "max_output_tokens": 64},
        "models": [
            {**ROUTE, "headers": {"Authorization": "Bearer synthetic", "X-A": "b"}}
        ],
    }

    observed = provenance(config, config["models"], "price")

    assert {
        key: observed[key] for key in _CREDENTIAL_FREE_HASHES
    } == _CREDENTIAL_FREE_HASHES
    assert observed["prompts"][0]["request_sha256"] == _CREDENTIAL_FREE_REQUEST


def _failed(validation, response):
    """The result of one fixture expected to pass that the validator rejects."""
    report = check_contract(
        {
            "validation": validation,
            "validation_fixtures": [
                {"name": "reply", "response": response, "expect": "pass"},
                {"name": "control", "response": "", "expect": "fail"},
            ],
        }
    )
    return report["fixtures"][0]


def test_failed_fixture_reports_the_rule_and_the_response():
    result = _failed({"allowed_values": ["billing"]}, "sales")

    assert result["reason"] == (
        'allowed_values: response was not an allowed value; response "sales"'
    )
    assert result["error"] == "fixture expectation did not match validator result"


@pytest.mark.parametrize(
    ("validation", "response", "reason"),
    [
        (
            {"max_chars": 20, "contains": "ok"},
            "nope",
            "contains: response did not contain 'ok'; response \"nope\"",
        ),
        (
            {"allowed_values": ["a"], "consumer": "raw_json"},
            "b",
            'allowed_values: response was not an allowed value; response "b"',
        ),
        ({"exact": "a"}, "", 'exact: empty response; response ""'),
        ({"exact": "a"}, "žltá", 'exact: exact match failed; response "žltá"'),
        (
            {"exact": "a"},
            "b\n\x1b[31m\u202e",
            'exact: exact match failed; response "b\\n\\u001b[31m\\u202e"',
        ),
        (
            {"exact": "a"},
            "b" * 81,
            f'exact: exact match failed; response "{"b" * 80}"…',
        ),
    ],
    ids=["combined", "consumer-config", "empty", "unicode", "control", "long"],
)
def test_failed_fixture_reason_covers_boundaries(validation, response, reason):
    assert _failed(validation, response)["reason"] == reason


def test_failed_fixture_reason_names_the_consumer_parser():
    validation = {
        "json_object": True,
        "allow_fenced_json": True,
        "consumer": "raw_json",
    }

    result = _failed(validation, "```json\n{}\n```")

    assert result["actual"] == "fail"
    assert result["reason"].startswith("consumer raw_json: invalid JSON; response ")


@pytest.mark.parametrize("padding", [0, 70, 76])
def test_failed_fixture_reason_redacts_key_shaped_text(padding):
    key = "sk-synthetic-secret-0123456789"

    reason = _failed({"exact": "a"}, "x" * padding + " " + key)["reason"]

    assert "sk-" not in reason


def test_contract_check_labels_each_prompt_fixture():
    fixtures = [
        {"name": "kept", "expected": "pass", "actual": "pass"},
        {"name": "broken", "expected": "fail", "actual": "pass"},
    ]
    report = {
        "ok": False,
        "fixtures": [],
        "tools": [],
        "prompt_fixtures": [{"prompt": "triage", "fixtures": fixtures}],
    }

    lines = format_contract_check(report).splitlines()

    assert lines[1].startswith("- ok: prompt triage fixture kept ")
    assert lines[2].startswith("- fail: prompt triage fixture broken ")


_UNDERSCORE_BASE = {
    "prompt": "Reply with ok.",
    "validation": {"exact": "ok"},
    "models": [{"provider": "mistral", "model": "mistral-small-latest"}],
}


def _config_hash(overrides):
    config = {**_UNDERSCORE_BASE, **overrides}
    return provenance(config, config["models"], "", ())["config_sha256"]


def _id_schema(kind):
    return {"type": "object", "properties": {"_id": {"type": kind}}}


def _sent(kind):
    """Each place where a `_` key is sent or validated against, holding `kind`."""
    model = _UNDERSCORE_BASE["models"][0]
    section = {"request": {"provider_options": {"mistral": {"_id": kind}}}}
    return {
        "provider section": section,
        "options without sections": {
            "request": {"provider_options": {"a": {"_id": kind}}}
        },
        "system prompt block": {"request": {"system_prompt": [{"_id": kind}]}},
        "header": {"models": [{**model, "headers": {"_x": kind}}]},
        "validation": {"validation": {"json_schema": _id_schema(kind)}},
        "tools": {"tools": [{"name": "t", "input_schema": _id_schema(kind)}]},
        "prompt schema": {
            "prompts": [{"name": "a", "validation": {"json_schema": _id_schema(kind)}}]
        },
        "environment named tools": {"environments": {"tools": section}},
    }


@pytest.mark.parametrize("place", list(_sent("string")))
def test_config_hash_moves_with_a_sent_or_validated_underscore_key(place):
    assert _config_hash(_sent("string")[place]) != _config_hash(_sent("integer")[place])


@pytest.mark.parametrize(
    "noted",
    [
        {"_note": "x"},
        {"_config_dir": "/somewhere"},
        {"models": [{**_UNDERSCORE_BASE["models"][0], "_note": "x"}]},
        {"request": {"_note": "x", "retry": {"_note": "x"}}},
        {"request": {"provider_options": {"mistral": {}, "_note": "x"}}},
        {"request": {"input_images": [{"_data_base64": "eA=="}]}},
        {"environments": {"tools": {"_note": "x"}, "_note": "x"}},
        {"aliases": {"validation": {"model": "m", "_note": "x"}, "_note": "x"}},
    ],
)
def test_config_hash_ignores_notes_and_runtime_values(noted):
    def strip(value):
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items() if not k.startswith("_")}
        if isinstance(value, list):
            return [strip(item) for item in value]
        return value

    assert _config_hash(noted) == _config_hash(strip(noted))


_HASH_ON_MAIN = "745b64e49652f6ab9812a1faf5b70f596b49a4070ee42c12181271ba6cc9032e"  # pragma: allowlist secret


def test_config_hash_without_kept_underscore_keys_is_unchanged():
    # The value earlier versions gave, so their records stay comparable.
    config = {
        "prompt": "p",
        "models": [{"provider": "mock", "model": "m", "response": "ok"}],
        "warmups": 0,
        "repetitions": 1,
    }
    noted = {**config, "_note": "x"}

    hashed = provenance(noted, config["models"], "", ())["config_sha256"]

    assert hashed == _HASH_ON_MAIN


@pytest.mark.parametrize(("boolean", "number"), [(True, 1), (False, 0)])
def test_shared_fixtures_do_not_hide_distinct_json_enums(boolean, number):
    def contract(member):
        return {
            "validation": {"json_schema": {"type": "object", "enum": [{"q": member}]}},
            "validation_fixtures": [
                {
                    "name": "flag",
                    "response": json.dumps({"q": boolean}),
                    "expect": "pass",
                },
                {
                    "name": "count",
                    "response": json.dumps({"q": number}),
                    "expect": "fail",
                },
            ],
        }

    config = {
        **contract(boolean),
        "prompts": [{"name": "check", "prompt": "Return a flag", **contract(number)}],
        "profiles": ["check"],
        "models": [{"provider": "mock", "model": "local"}],
    }
    result = check_contract(config)
    assert result["ok"] is False
    (prompt,) = result["prompt_fixtures"]
    assert prompt["prompt"] == "check"
    assert [row["actual"] for row in prompt["fixtures"]] == ["fail", "pass"]
    with pytest.raises(ValueError, match="validation fixtures failed"):
        run_benchmark(config)
