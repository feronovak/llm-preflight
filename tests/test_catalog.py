import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from llm_preflight import cli
from llm_preflight.catalog import (
    DISCOVERERS,
    classify_catalog_model,
    discover_models,
    resolve_models,
)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (
            {
                "model": "vendor/chat",
                "capabilities": {
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                },
            },
            ("text-chat", "official"),
        ),
        (
            {
                "model": "vendor/image",
                "capabilities": {"output_modalities": ["image"]},
            },
            ("image", "official"),
        ),
        ({"model": "gpt-realtime-2"}, ("realtime", "heuristic")),
        ({"model": "jev-latest"}, ("decision", "heuristic")),
        (
            {
                "model": "typesafe/jev-latest",
                "capabilities": {
                    "text_generation": "ready",
                    "output_modalities": ["text"],
                },
            },
            ("decision", "heuristic"),
        ),
        ({"model": "future-model"}, ("unknown", "unknown")),
    ],
)
def test_catalog_classification_prefers_metadata_and_is_conservative(model, expected):
    classified = classify_catalog_model(model)

    assert (classified["catalog_type"], classified["catalog_confidence"]) == expected


def test_catalog_ready_text_metadata_beats_a_misleading_model_name():
    classified = classify_catalog_model(
        {"model": "claude-omni-text", "capabilities": {"text_generation": "ready"}}
    )

    assert classified["catalog_type"] == "text-ready"


def test_anthropic_catalog_preserves_official_capabilities(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json",
        lambda *args, **kwargs: {
            "data": [
                {
                    "id": "claude-test",
                    "display_name": "Claude Test",
                    "capabilities": {"structured_outputs": {"supported": True}},
                }
            ]
        },
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")

    model = discover_models({"provider": "anthropic", "limit": 1})[0]

    assert model["catalog_type"] == "text-ready"
    assert model["capabilities"]["structured_outputs"]["supported"] is True
    assert model["capability_evidence"][0]["source"] == "official"


def test_xai_uses_language_models_for_official_modalities(monkeypatch):
    captured = []

    def fake_get_json(url, *args, **kwargs):
        captured.append(url)
        if not url.endswith("/language-models"):
            return {"models": []}
        return {
            "models": [
                {
                    "id": "grok-text",
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                    "fingerprint": "fp-test",
                }
            ]
        }

    monkeypatch.setattr("llm_preflight.catalog._get_json", fake_get_json)
    monkeypatch.setenv("XAI_API_KEY", "test")

    model = discover_models({"provider": "xai", "limit": 1})[0]

    assert captured == [
        "https://api.x.ai/v1/language-models",
        "https://api.x.ai/v1/image-generation-models",
        "https://api.x.ai/v1/video-generation-models",
    ]
    assert model["catalog_type"] == "text-ready"
    assert model["capabilities"]["fingerprint"] == "fp-test"


def test_openai_text_family_is_visible_as_a_probe_candidate(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json",
        lambda *args, **kwargs: {"data": [{"id": "gpt-5.5"}]},
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test")

    model = discover_models({"provider": "openai", "limit": 1})[0]

    assert model["catalog_type"] == "text-candidate"
    assert model["capabilities"]["adapter"] == "openai_responses"


@pytest.mark.parametrize(
    "model_id,cache_rate", [("gpt-6.1-sol", 0.1), ("gpt-6.1-terra", 0.05)]
)
def test_auto_example_discovers_gpt_6_1_with_current_pricing(
    monkeypatch, model_id, cache_rate
):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    config = json.loads(Path("benchmark.auto.example.json").read_text())
    source = next(s for s in config["discovery"] if s["provider"] == "openai")
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json",
        lambda *args, **kwargs: {"data": [{"id": model_id}, {"id": "gpt-6.1-image"}]},
    )

    models = discover_models(source)

    assert [m["model"] for m in models] == [model_id]
    assert models[0]["catalog_type"] == "text-candidate"
    assert models[0]["capabilities"]["adapter"] == "openai_responses"
    assert models[0]["cached_input_cost_per_million"] == cache_rate


def test_gemini_tts_is_not_a_generic_text_probe(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json",
        lambda *args, **kwargs: {
            "models": [
                {
                    "name": "models/gemini-2.5-flash-preview-tts",
                    "supportedGenerationMethods": ["generateContent"],
                }
            ]
        },
    )
    monkeypatch.setenv("GEMINI_API_KEY", "test")

    model = discover_models({"provider": "gemini", "limit": 1})[0]

    assert model["catalog_type"] == "audio"


def test_openrouter_normalization_and_limit(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json",
        lambda *args, **kwargs: {
            "data": [
                {
                    "id": "vendor/reasoner",
                    "name": "Reasoner",
                    "created": 2,
                    "context_length": 1000,
                    "supported_parameters": ["reasoning", "tools"],
                    "architecture": {
                        "input_modalities": ["text"],
                        "output_modalities": ["text"],
                    },
                    "pricing": {"prompt": "0.000001", "completion": "0.000002"},
                },
                {
                    "id": "vendor/other",
                    "name": "Other",
                    "created": 1,
                    "supported_parameters": [],
                    "pricing": {},
                },
            ]
        },
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    models = discover_models(
        {"provider": "openrouter", "include": "reason", "limit": 1}
    )
    assert [model["model"] for model in models] == ["vendor/reasoner"]
    assert models[0]["capabilities"]["reasoning"] is True
    assert models[0]["input_cost_per_million"] == 1
    assert models[0]["output_cost_per_million"] == 2
    assert models[0]["pricing_metadata"]["source"] == "openrouter routed"
    assert (
        datetime.fromisoformat(models[0]["pricing_metadata"]["as_of"]).date()
        <= datetime.now(timezone.utc).date()
    )


@pytest.mark.parametrize(
    "data",
    [
        None,
        [{}],
        [{"id": "vendor/a"}, {"name": "B"}],
        ["vendor/a"],
        [{"id": "vendor/a", "pricing": {"overrides": {}}}],
        [{"id": "vendor/a", "pricing": {"overrides": ["dearer"]}}],
    ],
)
def test_openrouter_refuses_a_malformed_listing(data, monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json", lambda *args, **kwargs: {"data": data}
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")

    with pytest.raises(ValueError, match="openrouter catalog listing is malformed"):
        discover_models({"provider": "openrouter", "limit": 1})


def _discover(provider, payload, monkeypatch, **settings):
    monkeypatch.setattr("llm_preflight.catalog._get_json", lambda *a, **k: payload)
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    source = {"provider": provider, "limit": 5, "api_key_env": None, **settings}
    source.setdefault("base_url", "https://example.com/v1")
    if provider == "gemini":
        del source["api_key_env"]
    return discover_models(source)


def _listing(provider, rows):
    models = provider in ("cohere", "gemini", "xai", "typesafe")
    return {"models" if models else "data": rows}


def _row(provider, model_id):
    """A row the provider's reader uses, with `model_id` where it reads the ID."""
    if provider in ("cohere", "typesafe"):
        return {"name": model_id, "endpoints": ["chat"]}
    if provider == "gemini":
        return {"name": model_id, "supportedGenerationMethods": ["generateContent"]}
    return {"id": model_id}


def _assert_refused(provider, payload, monkeypatch, **settings):
    with pytest.raises(ValueError, match=f"^{provider} catalog listing is malformed"):
        _discover(provider, payload, monkeypatch, **settings)


@pytest.mark.parametrize("provider", DISCOVERERS)
def test_discovery_refuses_a_malformed_listing(provider, monkeypatch):
    payloads = [None, [], "x", _listing(provider, "x"), _listing(provider, 5)]
    payloads += [_listing(provider, [row]) for row in (None, "x", [])]
    payloads += [_listing(provider, [_row(provider, i)]) for i in (5, ["x"], {"a": 1})]
    if provider != "typesafe":  # it reads an empty or null list as no models
        payloads += [_listing(provider, value) for value in (None, {}, "")]
    for payload in payloads:
        _assert_refused(provider, payload, monkeypatch)


@pytest.mark.parametrize("provider", DISCOVERERS)
@pytest.mark.parametrize("settings", [{}, {"include": "a"}, {"exclude": "a"}])
def test_discovery_refuses_a_null_model_id(provider, settings, monkeypatch):
    payload = _listing(provider, [_row(provider, None)])
    _assert_refused(provider, payload, monkeypatch, **settings)


@pytest.mark.parametrize("provider", sorted(set(DISCOVERERS) - {"typesafe"}))
def test_discovery_refuses_a_row_without_an_id(provider, monkeypatch):
    row = _row(provider, "a")
    del row["name" if "name" in row else "id"]
    _assert_refused(provider, _listing(provider, [row]), monkeypatch)


@pytest.mark.parametrize(
    ("provider", "field"),
    [
        ("anthropic", {"capabilities": "x"}),
        ("cohere", {"endpoints": None}),
        ("gemini", {"supportedGenerationMethods": 5}),
        ("openrouter", {"pricing": "x"}),
        ("openrouter", {"pricing": {"prompt": 10**400}}),
        ("openrouter", {"architecture": [1]}),
        ("openrouter", {"architecture": {"output_modalities": 5}}),
        ("openrouter", {"supported_parameters": True}),
        ("xai", {"output_modalities": 5}),
        ("anthropic", {"display_name": ["x"]}),
        ("gemini", {"displayName": {"a": 1}}),
        ("openrouter", {"name": []}),
        ("typesafe", {"description": ["x"]}),
    ],
)
def test_discovery_refuses_a_wrongly_typed_field(provider, field, monkeypatch):
    payload = _listing(provider, [{**_row(provider, "a"), **field}])
    _assert_refused(provider, payload, monkeypatch)


@pytest.mark.parametrize(
    "settings", [{"limit": 1}, {"limit": 5, "exclude": "claude-b"}]
)
def test_discovery_reads_past_a_bad_name_on_a_row_it_drops(settings, monkeypatch):
    rows = [
        {"id": "claude-a", "display_name": "A", "created_at": "2026-02"},
        {"id": "claude-b", "display_name": ["B"], "created_at": "2026-01"},
    ]

    models = _discover("anthropic", {"data": rows}, monkeypatch, **settings)

    assert [model["model"] for model in models] == ["claude-a"]


@pytest.mark.parametrize(
    "error",
    [
        json.JSONDecodeError("Expecting value", "<html>", 0),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        RecursionError(),
    ],
)
def test_discovery_refuses_a_response_that_cannot_be_decoded(error, monkeypatch):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr("llm_preflight.catalog._get_json", fail)

    with pytest.raises(ValueError, match=r"^openai catalog listing is malformed"):
        discover_models({"provider": "openai", "limit": 1, "api_key_env": None})


def test_typesafe_still_skips_rows_and_lists_it_read_as_empty(monkeypatch):
    for payload in ({"models": None}, {"models": {}}, {}):
        assert _discover("typesafe", payload, monkeypatch) == []
    rows = [{}, {"name": ""}, {"name": None, "id": "jev-1"}]

    models = _discover("typesafe", {"models": rows}, monkeypatch)

    assert [model["model"] for model in models] == ["jev-1"]


def test_discovery_does_not_blame_the_listing_for_a_header_it_cannot_send(
    monkeypatch,
):
    def fail(*args, **kwargs):
        raise TypeError("expected string or bytes-like object, got 'list'")

    monkeypatch.setattr("llm_preflight.catalog.require_http_url", lambda url: None)
    monkeypatch.setattr("llm_preflight.catalog.open_public_url", fail)

    with pytest.raises(ValueError, match=r"^discovery request cannot be sent"):
        discover_models(
            {
                "provider": "openai",
                "limit": 1,
                "api_key_env": None,
                "headers": {"x-team": ["a"]},
            }
        )


def test_gemini_filters_non_generation_models(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json",
        lambda *args, **kwargs: {
            "models": [
                {
                    "name": "models/gemini-test",
                    "displayName": "Gemini Test",
                    "supportedGenerationMethods": ["generateContent"],
                    "thinking": True,
                },
                {
                    "name": "models/embed-test",
                    "supportedGenerationMethods": ["embedContent"],
                },
            ]
        },
    )
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    models = discover_models({"provider": "gemini", "limit": 5})
    assert [model["model"] for model in models] == ["gemini-test"]
    assert models[0]["capabilities"]["reasoning"] is True


def test_gemini_discovery_keeps_the_provider_order_when_creation_dates_are_absent(
    monkeypatch,
):
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json",
        lambda *args, **kwargs: {
            "models": [
                {
                    "name": "models/gemini-new",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-old",
                    "supportedGenerationMethods": ["generateContent"],
                },
            ]
        },
    )
    monkeypatch.setenv("GEMINI_API_KEY", "test")

    models = discover_models({"provider": "gemini", "limit": 1})

    assert [model["model"] for model in models] == ["gemini-new"]


def test_xai_catalog_uses_native_language_models_endpoint_and_pricing(monkeypatch):
    captured = []

    def fake_get_json(url, key_env, headers=None):
        captured.append((url, key_env))
        if not url.endswith("/language-models"):
            return {"models": []}
        return {
            "models": [
                {
                    "id": "grok-4.3",
                    "created": 1,
                    "owned_by": "xai",
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                }
            ]
        }

    monkeypatch.setattr("llm_preflight.catalog._get_json", fake_get_json)
    monkeypatch.setenv("XAI_API_KEY", "test")
    models = discover_models({"provider": "xai", "limit": 1})
    assert captured == [
        ("https://api.x.ai/v1/language-models", "XAI_API_KEY"),
        ("https://api.x.ai/v1/image-generation-models", "XAI_API_KEY"),
        ("https://api.x.ai/v1/video-generation-models", "XAI_API_KEY"),
    ]
    assert models[0]["provider"] == "xai"
    assert models[0]["model"] == "grok-4.3"
    assert models[0]["input_cost_per_million"] == 1.25
    assert models[0]["output_cost_per_million"] == 2.5


def test_resolve_deduplicates_explicit_and_discovered(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        "llm_preflight.catalog.discover_models",
        lambda source, *_: [{"provider": "openai", "model": "same"}],
    )
    models = resolve_models(
        {
            "models": [{"provider": "openai", "model": "same"}],
            "discovery": [{"provider": "openai", "limit": 1}],
        }
    )
    assert len(models) == 1


def test_resolve_models_keeps_entries_with_distinct_names():
    models = resolve_models(
        {
            "models": [
                {"provider": "mock", "model": "same-id", "name": "route-a"},
                {"provider": "mock", "model": "same-id", "name": "route-b"},
            ]
        }
    )

    assert [model["name"] for model in models] == ["route-a", "route-b"]


@pytest.mark.parametrize(
    "entries",
    [
        [
            {"provider": "mock", "model": "same-id", "base_url": "https://a.test"},
            {"provider": "mock", "model": "same-id", "base_url": "https://b.test"},
        ],
        [
            {"provider": "mock", "model": "same-id"},
            {"provider": "mock", "model": "same-id", "name": "same-id"},
        ],
        [
            {"provider": "mock", "model": "same-id", "name": "\u00c9"},
            {"provider": "mock", "model": "same-id", "name": "\u00c9"},
        ],
    ],
)
def test_resolve_models_refuses_entries_sharing_provider_model_and_name(
    monkeypatch, entries
):
    def fail_discovery(source, *_):
        raise AssertionError("discovery must not run before the refusal")

    monkeypatch.setattr("llm_preflight.catalog.discover_models", fail_discovery)

    with pytest.raises(ValueError, match=r"models\[0\] and models\[1\] share"):
        resolve_models(
            {"models": entries, "discovery": [{"provider": "openai", "limit": 1}]}
        )


def test_resolve_models_compares_names_exactly_without_casefolding():
    models = resolve_models(
        {
            "models": [
                {"provider": "mock", "model": "m", "name": "Route"},
                {"provider": "mock", "model": "m", "name": "route"},
            ]
        }
    )

    assert [model["name"] for model in models] == ["Route", "route"]


def test_discovery_row_repeating_a_config_row_is_skipped_with_a_warning(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        "llm_preflight.catalog.discover_models",
        lambda source, *_: [{"provider": "openai", "model": "same"}],
    )
    notes = []

    models = resolve_models(
        {
            "models": [{"provider": "openai", "model": "same", "name": "mine"}],
            "discovery": [{"provider": "openai", "limit": 1}],
        },
        notes=notes,
    )

    assert [model["name"] for model in models] == ["mine"]
    assert [(n["provider"], n["model"], n["code"]) for n in notes] == [
        ("openai", "same", "discovery_duplicate")
    ]
    assert "mine" in notes[0]["message"]


def test_two_discovery_sources_returning_one_model_warn_once(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        "llm_preflight.catalog.discover_models",
        lambda source, *_: [{"provider": "openai", "model": "same"}],
    )
    notes = []

    models = resolve_models(
        {"discovery": [{"provider": "openai", "limit": 1}] * 2}, notes=notes
    )

    assert len(models) == 1
    assert [n["code"] for n in notes] == ["discovery_duplicate"]


def test_model_label_names_only_entries_sharing_a_model():
    from llm_preflight.catalog import model_label

    models = [
        {"provider": "mock", "model": "same-id", "name": "route-a"},
        {"provider": "mock", "model": "same-id", "name": "route-b"},
        {"provider": "mock", "model": "solo", "name": "custom"},
    ]

    assert [model_label(model, models) for model in models] == [
        "mock:same-id (route-a)",
        "mock:same-id (route-b)",
        "mock:solo",
    ]


def test_resolve_enriches_matching_direct_model_from_openrouter_metadata():
    models = resolve_models(
        {
            "models": [
                {"provider": "openai", "model": "gpt-new"},
                {
                    "provider": "openrouter",
                    "model": "openai/gpt-new",
                    "capabilities": {
                        "input_modalities": ["text"],
                        "output_modalities": ["text"],
                        "supported_parameters": ["max_tokens"],
                    },
                },
            ]
        }
    )

    assert models[0]["catalog_type"] == "text-chat"
    assert models[0]["catalog_confidence"] == "aggregator"
    assert models[0]["capabilities"]["supported_parameters"] == ["max_tokens"]


def test_resolve_enriches_anthropic_version_separator_match():
    models = resolve_models(
        {
            "models": [
                {
                    "provider": "anthropic",
                    "model": "claude-opus-4-8",
                    "capabilities": {"text_generation": "ready"},
                },
                {
                    "provider": "openrouter",
                    "model": "anthropic/claude-opus-4.8",
                    "capabilities": {
                        "output_modalities": ["text"],
                        "supported_parameters": ["temperature"],
                    },
                },
            ]
        }
    )

    assert models[0]["capabilities"]["supported_parameters"] == ["temperature"]
    assert models[0]["capability_evidence"][-1]["source"] == "openrouter-normalized"


@pytest.mark.parametrize(
    ("provider", "author", "model_id", "native_adapter"),
    [
        ("anthropic", "anthropic", "claude-opus-5-5", "anthropic_messages"),
        ("xai", "x-ai", "grok-4.7", "xai_chat"),
    ],
)
def test_router_enrichment_preserves_official_native_adapter(
    provider, author, model_id, native_adapter
):
    models = resolve_models(
        {
            "models": [
                {
                    "provider": provider,
                    "model": model_id,
                    "catalog_type": "text-ready",
                    "catalog_confidence": "official",
                    "capabilities": {
                        "text_generation": "ready",
                        "adapter": native_adapter,
                    },
                },
                {
                    "provider": "openrouter",
                    "model": f"{author}/{model_id}",
                    "capabilities": {
                        "output_modalities": ["text"],
                        "adapter": "openrouter_chat",
                        "supported_parameters": ["max_tokens"],
                    },
                },
            ]
        }
    )

    assert models[0]["capabilities"]["adapter"] == native_adapter
    assert models[0]["catalog_confidence"] == "official"
    assert models[0]["capabilities"]["supported_parameters"] == ["max_tokens"]


def test_openrouter_enrichment_does_not_reclassify_official_decision_models():
    models = resolve_models(
        {
            "models": [
                {
                    "provider": "typesafe",
                    "model": "jev-latest",
                    "catalog_type": "decision",
                    "catalog_confidence": "official",
                    "capabilities": {"text_generation": None},
                },
                {
                    "provider": "openrouter",
                    "model": "typesafe/jev-latest",
                    "capabilities": {
                        "output_modalities": ["text"],
                        "supported_parameters": ["temperature"],
                    },
                },
            ]
        }
    )

    assert models[0]["catalog_type"] == "decision"
    assert models[0]["catalog_confidence"] == "official"
    assert models[0]["capabilities"].get("text_generation") is None
    assert models[1]["provider"] == "openrouter"
    assert models[1]["catalog_type"] == "decision"


def test_openrouter_does_not_promote_a_native_text_candidate_to_ready():
    models = resolve_models(
        {
            "models": [
                {
                    "provider": "deepseek",
                    "model": "deepseek-flash",
                    "catalog_type": "text-candidate",
                    "capabilities": {
                        "text_generation": "candidate",
                        "adapter": "openai_compatible_chat",
                    },
                },
                {
                    "provider": "openrouter",
                    "model": "deepseek/deepseek-flash",
                    "capabilities": {
                        "output_modalities": ["text"],
                        "text_generation": "ready",
                        "adapter": "openrouter_chat",
                    },
                },
            ]
        }
    )

    assert models[0]["catalog_type"] == "text-candidate"
    assert models[0]["capabilities"]["text_generation"] == "candidate"
    assert models[0]["capabilities"]["adapter"] == "openai_compatible_chat"


def test_resolve_adds_public_registry_pricing_and_preserves_overrides(
    snapshot_review_day,
):
    models = resolve_models(
        {
            "models": [
                {"provider": "openai", "model": "gpt-5.4-mini"},
                {"provider": "gemini", "model": "gemini-3.6-flash"},
                {"provider": "anthropic", "model": "claude-opus-4-8"},
                {
                    "provider": "openai",
                    "model": "gpt-4.1",
                    "input_cost_per_million": 99,
                    "output_cost_per_million": 100,
                },
            ]
        }
    )
    assert models[0]["input_cost_per_million"] == 0.75
    assert models[0]["output_cost_per_million"] == 4.5
    assert models[1]["input_cost_per_million"] == 0.75
    assert models[1]["output_cost_per_million"] == 3.75
    assert models[2]["input_cost_per_million"] == 5
    assert models[2]["output_cost_per_million"] == 25
    assert models[3]["input_cost_per_million"] == 99
    assert models[3]["output_cost_per_million"] == 100


def test_catalog_rejects_non_http_base_url_before_opening(monkeypatch):
    opened = False

    def should_not_open(*args, **kwargs):
        nonlocal opened
        opened = True

    monkeypatch.setattr("urllib.request.urlopen", should_not_open)
    with pytest.raises(ValueError, match="http or https"):
        discover_models(
            {
                "provider": "openai_compatible",
                "base_url": "file:///etc",
                "limit": 1,
            }
        )
    assert opened is False


def test_openrouter_encodes_list_query_values_as_repeated_parameters(monkeypatch):
    captured = []
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json",
        lambda url, *_args, **_kwargs: captured.append(url) or {"data": []},
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")

    discover_models(
        {
            "provider": "openrouter",
            "output_modalities": ["text", "image"],
            "limit": 1,
        }
    )

    assert "output_modalities=text&output_modalities=image" in captured[0]


def test_deepseek_catalog_marks_flash_as_a_text_probe_candidate(monkeypatch):
    captured = []

    def fake_get_json(url, *args, **kwargs):
        captured.append(url)
        return {"data": [{"id": "deepseek-flash"}]}

    monkeypatch.setattr("llm_preflight.catalog._get_json", fake_get_json)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")

    model = discover_models({"provider": "deepseek", "limit": 1})[0]

    assert captured == ["https://api.deepseek.com/v1/models"]
    assert model["provider"] == "deepseek"
    assert model["model"] == "deepseek-flash"
    assert model["catalog_type"] == "text-candidate"
    assert model["capabilities"]["adapter"] == "openai_compatible_chat"
    assert model["input_cost_per_million"] == 0.3


def test_qwen_catalog_marks_max_as_a_text_probe_candidate(monkeypatch):
    captured = []

    def fake_get_json(url, *args, **kwargs):
        captured.append(url)
        return {"data": [{"id": "qwen3.8-max"}, {"id": "qwen-tts"}]}

    monkeypatch.setattr("llm_preflight.catalog._get_json", fake_get_json)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test")

    models = discover_models({"provider": "qwen", "limit": 5})

    assert captured == ["https://dashscope-intl.aliyuncs.com/compatible-mode/v1/models"]
    assert [model["model"] for model in models] == ["qwen3.8-max", "qwen-tts"]
    assert models[0]["catalog_type"] == "text-candidate"
    assert models[0]["capabilities"]["adapter"] == "openai_compatible_chat"
    assert models[0]["input_cost_per_million"] == 2.0
    assert models[1]["catalog_type"] == "audio"


def test_auto_example_discovers_glm_5_3_through_openrouter(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    source = next(
        s
        for s in json.loads(Path("benchmark.auto.example.json").read_text())[
            "discovery"
        ]
        if s.get("include") == r"^z-ai/glm-5\.3$"
    )
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json",
        lambda *_args: {
            "data": [
                {
                    "id": "z-ai/glm-5.3",
                    "architecture": {
                        "input_modalities": ["text"],
                        "output_modalities": ["text"],
                    },
                    "supported_parameters": ["reasoning", "temperature"],
                    "pricing": {"prompt": "0.00000012", "completion": "0.000004"},
                }
            ]
        },
    )
    model = discover_models(source)[0]
    assert model["model"] == "z-ai/glm-5.3"
    assert model["capabilities"]["adapter"] == "openrouter_chat"
    assert model["input_cost_per_million"] == pytest.approx(0.12)
    assert model["output_cost_per_million"] == 4


def test_typesafe_catalog_marks_jev_as_a_decision_model(monkeypatch):
    captured = []

    def fake_get_json(url, *args, **kwargs):
        captured.append(url)
        return {
            "models": [
                {
                    "name": "jev-latest",
                    "description": "TypeSafe System One model",
                    "release_date": "2026-09-15",
                }
            ]
        }

    monkeypatch.setattr("llm_preflight.catalog._get_json", fake_get_json)
    monkeypatch.setenv("TYPESAFE_API_KEY", "test")

    model = discover_models({"provider": "typesafe", "limit": 1})[0]

    assert captured == ["https://api.typesafe.ai/v1/models"]
    assert model["provider"] == "typesafe"
    assert model["model"] == "jev-latest"
    assert model["catalog_type"] == "decision"
    assert model["catalog_confidence"] == "official"
    assert model["capabilities"].get("text_generation") is None
    assert model["input_cost_per_million"] == 0.042
    assert model["output_cost_per_million"] == 0.0


@pytest.mark.parametrize(
    "model_id",
    [
        "gemini-4-argon",
        "gemini-4-carbon",
        "gemini-4-hydrogen",
        "gemini-4-neon",
        "gemini-helium",
    ],
)
def test_gemini_4_discovery_keeps_limits_and_does_not_claim_sampling_support(
    monkeypatch, snapshot_review_day, model_id
):
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json",
        lambda *args, **kwargs: {
            "models": [
                {
                    "name": f"models/{model_id}",
                    "supportedGenerationMethods": ["generateContent"],
                    "inputTokenLimit": 1048576,
                    "outputTokenLimit": 65536,
                    "thinking": True,
                    "temperature": 1,
                    "maxTemperature": 2,
                }
            ]
        },
    )
    model = discover_models({"provider": "gemini", "limit": 1})[0]
    assert model["model"] == model_id
    assert model["context_length"] == 1048576
    assert model["max_output_tokens"] == 65536
    assert model["capabilities"]["temperature"] is False
    assert model["capabilities"]["max_temperature"] is None
    assert model["capabilities"]["reasoning"] is True
    assert model["capabilities"]["text_generation"] == "candidate"
    assert model["capabilities"]["adapter"] == "gemini_generate_content"
    assert model["pricing_metadata"]["source"] == "official snapshot"


@pytest.mark.parametrize(
    "provider,model_id",
    [
        ("xai", "grok-4.7"),
        ("gemini", "gemini-4-carbon"),
        ("gemini", "gemini-3.8-flash"),
    ],
)
def test_auto_watch_includes_current_direct_flagships(provider, model_id):
    import re

    config = json.loads(Path("benchmark.auto.example.json").read_text())
    source = next(s for s in config["discovery"] if s["provider"] == provider)
    assert re.search(source["include"], model_id)
    if provider == "gemini":
        assert not re.search(source["include"], "gemini-3.5-flash")


def _plain_http_discovery(monkeypatch, sent):
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *_a, **_k: [(2, 1, 6, "", ("93.184.216.34", 80))],
    )

    def fake_open(request, timeout):
        sent.append(request)
        raise ValueError("offline")

    monkeypatch.setattr("llm_preflight.catalog.open_public_url", fake_open)


@pytest.mark.parametrize(
    ("extra", "field"),
    [
        ({"api_key_env": "CUSTOM_KEY"}, "api_key_env"),  # pragma: allowlist secret
        (
            {"headers": {"X-Api-Key": "fake"}},
            "headers.X-Api-Key",
        ),  # pragma: allowlist secret
    ],
)
def test_discovery_over_http_with_a_credential_is_refused(monkeypatch, extra, field):
    monkeypatch.setenv("CUSTOM_KEY", "fake-key")
    sent: list = []
    _plain_http_discovery(monkeypatch, sent)
    source = {
        "provider": "openai_compatible",
        "base_url": "http://api.example.test/v1",
        "limit": 1,
        **extra,
    }
    with pytest.raises(ValueError, match=f"https.*{field}"):
        discover_models(source)
    assert sent == []


def test_discovery_over_http_without_a_credential_still_requests(monkeypatch):
    sent: list = []
    _plain_http_discovery(monkeypatch, sent)
    source = {
        "provider": "openai_compatible",
        "base_url": "http://api.example.test/v1",
        "limit": 1,
    }
    with pytest.raises(ValueError, match="offline"):
        discover_models(source)
    assert sent[0].full_url == "http://api.example.test/v1/models"


@pytest.mark.parametrize("mode", [["--dry-run"], []], ids=["dry-run", "live"])
def test_discovery_without_base_url_is_refused_before_any_request(
    monkeypatch, tmp_path, capsys, own_results, mode
):
    sent: list = []
    monkeypatch.setattr("llm_preflight.catalog.open_public_url", sent.append)
    monkeypatch.setattr("llm_preflight.transport.open_public_url", sent.append)
    config = tmp_path / "config.json"
    source = {"provider": "openai_compatible", "limit": 1}
    config.write_text(json.dumps({"prompt": "Hi", "discovery": [source]}))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), *mode])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    errors = [line for line in capsys.readouterr().err.splitlines() if "error:" in line]
    assert len(errors) == 1
    assert "provider 'openai_compatible' requires base_url" in errors[0]
    assert sent == []


@pytest.mark.parametrize(
    ("mode", "code"),
    [(["--dry-run"], 2), ([], 2), (["--catalog"], 2), (["--doctor"], 1)],
    ids=["dry-run", "live", "catalog", "doctor"],
)
def test_no_source_is_read_when_a_later_one_has_no_base_url(
    monkeypatch, tmp_path, capsys, own_results, mode, code
):
    sent: list = []
    _plain_http_discovery(monkeypatch, sent)
    config = tmp_path / "config.json"
    sources = [
        {"provider": "openai", "limit": 1, "api_key_env": None},
        {"provider": "openai_compatible", "limit": 1},
    ]
    config.write_text(json.dumps({"prompt": "Hi", "discovery": sources}))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), *mode])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == code
    output = capsys.readouterr()
    assert "requires base_url" in output.out + output.err
    assert sent == []


_GOOD_SOURCE = {"provider": "openai", "limit": 1, "api_key_env": None}
_CUSTOM = {"provider": "openai_compatible", "limit": 1}
_REFUSED_SOURCES = {
    "no-limit": ({"provider": "openai"}, "positive 'limit'"),
    "zero-limit": ({"provider": "openai", "limit": 0}, "positive 'limit'"),
    "negative-limit": ({"provider": "openai", "limit": -1}, "positive 'limit'"),
    "unsupported": ({"provider": "zai", "limit": 1}, "unsupported for provider"),
    "no-base-url": (_CUSTOM, "requires base_url"),
    "empty-base-url": ({**_CUSTOM, "base_url": ""}, "requires base_url"),
    "empty-default": ({**_GOOD_SOURCE, "base_url": ""}, "cannot be used"),
    "masked": ({**_CUSTOM, "base_url": "https://a.example/[REDACTED]"}, "masked"),
    "scheme": ({**_CUSTOM, "base_url": "ftp://a.example/v1"}, "http or https"),
    "user-name": (
        {**_CUSTOM, "base_url": "https://someone@a.example/v1"},
        "embedded credentials",
    ),
    "loopback": ({**_CUSTOM, "base_url": "https://127.0.0.1/v1"}, "public host"),
    "localhost": ({**_CUSTOM, "base_url": "https://localhost/v1"}, "public host"),
    "private": ({**_CUSTOM, "base_url": "https://10.0.0.1/v1"}, "public host"),
    "http-credential": (
        {
            **_CUSTOM,
            "base_url": "http://a.example/v1",
            "api_key_env": "CUSTOM_KEY",  # pragma: allowlist secret
        },
        "https when a credential",
    ),
    "unset-default-key": ({"provider": "openai", "limit": 1}, "OPENAI_API_KEY"),
    "unset-custom-key": (
        {
            **_CUSTOM,
            "base_url": "https://a.example/v1",
            "api_key_env": "CUSTOM_KEY",  # pragma: allowlist secret
        },
        "'CUSTOM_KEY' is not set",
    ),
    "gemini-without-key": (
        {"provider": "gemini", "limit": 1, "api_key_env": None},
        "None is not set",
    ),
    "bad-include": ({**_GOOD_SOURCE, "include": "("}, "invalid include regex"),
    "bad-exclude": ({**_GOOD_SOURCE, "exclude": "["}, "invalid exclude regex"),
    "oversized-repeat": (
        {**_GOOD_SOURCE, "include": "a{99999999999}"},
        "invalid include regex",
    ),
}


@pytest.mark.parametrize(
    ("refused", "message"), _REFUSED_SOURCES.values(), ids=_REFUSED_SOURCES
)
def test_no_source_is_read_when_a_later_one_is_refused(monkeypatch, refused, message):
    sent: list = []
    looked_up: list = []
    _plain_http_discovery(monkeypatch, sent)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("CUSTOM_KEY", raising=False)
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *a, **k: looked_up.append(a),
    )

    with pytest.raises(ValueError, match=message) as error:
        resolve_models({"discovery": [_GOOD_SOURCE, refused]})

    assert sent == []
    assert looked_up == []
    assert "someone" not in str(error.value)


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        (["--dry-run"], 2),
        ([], 2),
        (["--catalog"], 2),
        (["--pricing-check"], 2),
        (["--doctor"], 1),
    ],
    ids=["dry-run", "live", "catalog", "pricing-check", "doctor"],
)
def test_a_command_reads_no_source_when_a_later_one_is_refused(
    monkeypatch, tmp_path, capsys, own_results, mode, code
):
    sent: list = []
    _plain_http_discovery(monkeypatch, sent)
    config = tmp_path / "config.json"
    url = "https://someone:hunter2@a.example/v1"  # pragma: allowlist secret
    refused = {**_CUSTOM, "base_url": url}
    sources = [_GOOD_SOURCE, refused]
    config.write_text(json.dumps({"prompt": "Hi", "discovery": sources}))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), *mode])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == code
    output = capsys.readouterr()
    assert "embedded credentials" in output.out + output.err
    assert "hunter2" not in output.out + output.err
    assert sent == []


@pytest.mark.parametrize(
    "later",
    [
        {**_CUSTOM, "base_url": "https://a.example/v1"},
        {**_CUSTOM, "base_url": "https://a.example/v1", "api_key_env": ""},
        {**_GOOD_SOURCE, "include": "", "exclude": ""},
    ],
    ids=["no-key-needed", "empty-key-name", "empty-regex"],
)
def test_a_later_source_that_needs_no_key_is_still_read(monkeypatch, later):
    sent: list = []
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json",
        lambda url, *a: sent.append(url) or {"data": []},
    )

    assert resolve_models({"discovery": [_GOOD_SOURCE, later]}) == []
    assert len(sent) == 2


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        (["--dry-run"], 2),
        ([], 2),
        (["--catalog"], 2),
        (["--pricing-check"], 2),
        (["--doctor"], 1),
    ],
    ids=["dry-run", "live", "catalog", "pricing-check", "doctor"],
)
@pytest.mark.parametrize(
    ("refused", "message"),
    [
        ({"provider": "openai", "limit": 1}, "'OPENAI_API_KEY' is not set"),
        ({**_GOOD_SOURCE, "include": "("}, "invalid include regex"),
    ],
    ids=["unset-key", "bad-regex"],
)
def test_a_command_reads_no_source_before_refusing_a_key_or_regex(
    monkeypatch, tmp_path, capsys, own_results, mode, code, refused, message
):
    sent: list = []
    _plain_http_discovery(monkeypatch, sent)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    config = tmp_path / "config.json"
    sources = [_GOOD_SOURCE, refused]
    config.write_text(json.dumps({"prompt": "Hi", "discovery": sources}))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), *mode])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == code
    output = capsys.readouterr()
    assert message in output.out + output.err
    assert sent == []


def test_discovery_error_echoing_key_is_redacted(monkeypatch):
    from llm_preflight.redaction import redact_secrets

    key = "abcdEFGH12345678ijkl"
    monkeypatch.setenv("DISCOVERY_TEST_KEY", key)

    def echo_key(request, timeout):
        raise ValueError(f"rejected credential {key}")

    monkeypatch.setattr("llm_preflight.catalog.require_http_url", lambda url: None)
    monkeypatch.setattr("llm_preflight.catalog.open_public_url", echo_key)
    with pytest.raises(ValueError) as error:
        discover_models(
            {"provider": "openai", "limit": 1, "api_key_env": "DISCOVERY_TEST_KEY"}
        )
    assert redact_secrets(str(error.value)) == "rejected credential [REDACTED]"


@pytest.mark.parametrize("provider", ["anthropic", "gemini"])
def test_native_discovery_error_echoing_key_is_redacted(monkeypatch, provider):
    from llm_preflight.redaction import redact_secrets

    key = "abcdEFGH12345678ijkl"
    monkeypatch.setenv("DISCOVERY_TEST_KEY", key)

    def echo_key(*args, **kwargs):
        raise ValueError(f"rejected credential {key}")

    monkeypatch.setattr("llm_preflight.catalog._get_json", echo_key)
    with pytest.raises(ValueError) as error:
        discover_models(
            {"provider": provider, "limit": 1, "api_key_env": "DISCOVERY_TEST_KEY"}
        )
    assert redact_secrets(str(error.value)) == "rejected credential [REDACTED]"


def test_auto_example_selects_no_retired_or_soon_retiring_model():
    import re

    from llm_preflight.retirements import PUBLIC_RETIREMENTS

    sources = json.loads(Path("benchmark.auto.example.json").read_text())["discovery"]
    selected = [
        (provider, model, row)
        for (provider, model), row in PUBLIC_RETIREMENTS.items()
        for source in sources
        if source["provider"] == provider
        and source.get("include")
        and re.search(source["include"], model)
        and row["status"] != "active"
        and row.get("retirement_date", "0000") < "2027-02-01"
    ]
    assert selected == []


@pytest.mark.parametrize("limit", [0, -1])
def test_discovery_refuses_a_limit_below_one_before_any_request(monkeypatch, limit):
    monkeypatch.setattr(
        "llm_preflight.catalog.open_public_url",
        lambda *a, **k: pytest.fail("no request may be sent"),
    )

    with pytest.raises(ValueError, match="requires a positive 'limit'"):
        discover_models({"provider": "openai", "limit": limit})


@pytest.mark.parametrize("price", ["-1", "nan", "inf"])
def test_openrouter_negative_price_is_unknown(price, monkeypatch):
    row = {"id": "openrouter/auto", "pricing": {"prompt": price, "completion": price}}
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json", lambda *args, **kwargs: {"data": [row]}
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")

    (model,) = discover_models({"provider": "openrouter", "limit": 1})

    assert model.get("input_cost_per_million") is None
    assert model.get("output_cost_per_million") is None


@pytest.mark.parametrize(
    "fee,priced",
    [("0.1", False), ("-1", False), ("", False), ("0", True), (0, True), (None, True)],
)
@pytest.mark.parametrize("charge", ["request", "web_search", "internal_reasoning"])
def test_openrouter_request_fee_leaves_the_price_unknown(
    fee, priced, charge, monkeypatch
):
    pricing = {"prompt": "0", "completion": "0"}
    if fee is not None:
        pricing[charge] = fee
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json",
        lambda *args, **kwargs: {"data": [{"id": "vendor/song", "pricing": pricing}]},
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")

    (model,) = discover_models({"provider": "openrouter", "limit": 1})

    assert (model.get("input_cost_per_million") is not None) is priced
    assert (model.get("output_cost_per_million") is not None) is priced
    assert ("pricing_metadata" in model) is priced


@pytest.mark.parametrize("fee,code,unknown", [("0.1", 1, 1), ("0", 0, 0)])
@pytest.mark.parametrize("charge", ["request", "web_search", "internal_reasoning"])
def test_pricing_check_fails_for_a_model_with_a_request_fee(
    fee, code, unknown, tmp_path, charge, monkeypatch, capsys
):
    pricing = {"prompt": "0.000001", "completion": "0.000002", charge: fee}
    exit_code, summary = _openrouter_pricing_check(
        monkeypatch, tmp_path, capsys, pricing
    )
    assert exit_code == code
    assert summary["unknown"] == unknown


def _openrouter_pricing_check(monkeypatch, tmp_path, capsys, pricing):
    monkeypatch.setattr(
        "llm_preflight.catalog._get_json",
        lambda *args, **kwargs: {"data": [{"id": "vendor/song", "pricing": pricing}]},
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    path = tmp_path / "benchmark.json"
    path.write_text(
        json.dumps(
            {"prompt": "hi", "discovery": [{"provider": "openrouter", "limit": 1}]}
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(path), "--pricing-check", "--no-env-file"]
    )

    try:
        cli.main()
        exit_code = 0
    except SystemExit as stop:
        exit_code = stop.code

    return exit_code, json.loads(capsys.readouterr().out)["summary"]


def _openrouter_priced(monkeypatch, pricing, model_id="vendor/long"):
    payload = {"data": [{"id": model_id, "pricing": pricing}]}
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setattr("llm_preflight.catalog._get_json", lambda *a, **k: payload)
    (model,) = discover_models({"provider": "openrouter", "limit": 1})
    return model


_BASE_PRICES = {"prompt": "0.000001", "completion": "0.000002"}
_DEARER = {"prompt": "0.000003", "completion": "0.000004"}


@pytest.mark.parametrize("price", [False, True])
@pytest.mark.parametrize(
    "field",
    [
        "prompt",
        "completion",
        "input_cache_write",
        "request",
        "web_search",
        "internal_reasoning",
    ],
)
def test_openrouter_boolean_rate_is_unknown(monkeypatch, field, price):
    model = _openrouter_priced(monkeypatch, {**_BASE_PRICES, field: price})
    assert "pricing_metadata" not in model
    assert "pricing_tiers" not in model


@pytest.mark.parametrize("price,code", [(False, 1), (True, 1), (0, 0), ("0", 0)])
def test_openrouter_pricing_check_distinguishes_boolean_from_zero(
    monkeypatch, tmp_path, capsys, price, code
):
    pricing = {"prompt": price, "completion": price}
    exit_code, summary = _openrouter_pricing_check(
        monkeypatch, tmp_path, capsys, pricing
    )
    assert exit_code == code
    assert summary["unknown"] == code


def _tier(limit, input_rate, output_rate, **rates):
    size = {} if limit is None else {"up_to_input_tokens": limit}
    return {
        **size,
        "input_cost_per_million": input_rate,
        "output_cost_per_million": output_rate,
        **rates,
    }


@pytest.mark.parametrize(
    ("overrides", "tiers"),
    [
        (
            [{"min_prompt_tokens": 200_000, **_DEARER}],
            [
                _tier(200_000, 1, 2),
                _tier(None, 3, 4, cached_input_cost_per_million=3),
            ],
        ),
        (
            [
                {"min_prompt_tokens": 256_000, "prompt": "0.000005"},
                {"min_prompt_tokens": 128_000, "completion": "0.000004"},
            ],
            [
                _tier(128_000, 1, 2),
                _tier(256_000, 1, 4, cached_input_cost_per_million=1),
                _tier(None, 5, 2, cached_input_cost_per_million=5),
            ],
        ),
    ],
    ids=["one-size", "two-unsorted-sizes-with-missing-keys"],
)
def test_openrouter_prices_by_prompt_size_become_tiers(overrides, tiers, monkeypatch):
    model = _openrouter_priced(monkeypatch, {**_BASE_PRICES, "overrides": overrides})

    assert model["pricing_tiers"] == [pytest.approx(tier) for tier in tiers]
    assert model["input_cost_per_million"] == 1
    assert model["pricing_metadata"]["prompt_sizes"] == "all"


@pytest.mark.parametrize(
    "overrides",
    [
        [{"min_unit_index": 2, **_DEARER}],
        [{"min_prompt_tokens": 10, "utc_start": "01:00", **_DEARER}],
        [{"min_prompt_tokens": 10, "region": "eu", **_DEARER}],
        [{**_DEARER}],
        [{"min_prompt_tokens": 10, **_DEARER}, {"min_prompt_tokens": 10}],
        [{"min_prompt_tokens": 0, **_DEARER}],
        [{"min_prompt_tokens": "10", **_DEARER}],
        [{"min_prompt_tokens": 10, "prompt": "-1"}],
        [{"min_prompt_tokens": 10, "completion": None}],
    ],
)
def test_openrouter_unreadable_size_price_is_unknown(overrides, monkeypatch):
    model = _openrouter_priced(monkeypatch, {**_BASE_PRICES, "overrides": overrides})

    assert "input_cost_per_million" not in model
    assert "output_cost_per_million" not in model
    assert "pricing_tiers" not in model


_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday"]
_WEEKEND = ["saturday", "sunday"]


def _window(start, end, prices, days=None):
    listed = {"utc_start": start, "utc_end": end, **prices}
    return listed if days is None else {"utc_days": days, **listed}


def _hourly(now, *overrides):
    """A listing read while `now` is the price in effect."""
    return {**now, "overrides": list(overrides)}


_DEAR_INPUT = {"prompt": "0.000003", "completion": "0.000002"}
_DEAR_OUTPUT = {"prompt": "0.000001", "completion": "0.000004"}


@pytest.mark.parametrize(
    "now", [_BASE_PRICES, _DEAR_INPUT, _DEAR_OUTPUT], ids=["cheap", "input", "output"]
)
@pytest.mark.parametrize(
    "overrides",
    [
        [
            _window(100, 400, _DEAR_INPUT),
            _window(400, 600, _DEAR_OUTPUT),
            _window(600, 100, _BASE_PRICES),
        ],
        [
            {"utc_days": _WEEKEND, **_BASE_PRICES},
            _window(0, 100, _DEAR_INPUT, _WEEKDAYS),
            _window(100, 1030, _DEAR_OUTPUT, _WEEKDAYS),
            _window(1030, 0, _BASE_PRICES, _WEEKDAYS),
        ],
        # A listed day's window past midnight stays within that day.
        [
            {"utc_days": _WEEKEND, **_BASE_PRICES},
            _window(2200, 200, _DEAR_INPUT, _WEEKDAYS),
            _window(200, 2200, _DEAR_OUTPUT, _WEEKDAYS),
        ],
        [
            _window(2200, 200, _DEAR_INPUT, ["sunday"]),
            _window(200, 2200, _DEAR_OUTPUT, ["sunday"]),
            {"utc_days": [*_WEEKDAYS, "saturday"], **_BASE_PRICES},
        ],
    ],
    ids=["over-midnight", "weekdays", "weekdays-past-midnight", "sunday"],
)
def test_openrouter_hour_prices_use_the_dearest_rate(now, overrides, monkeypatch):
    model = _openrouter_priced(monkeypatch, _hourly(now, *overrides))

    assert model["input_cost_per_million"] == pytest.approx(3)
    assert model["output_cost_per_million"] == pytest.approx(4)
    assert model["pricing_tiers"] == [
        pytest.approx(_tier(None, 3, 4, cached_input_cost_per_million=3))
    ]
    assert model["pricing_metadata"]["prompt_sizes"] == "all"


@pytest.mark.parametrize(
    ("model_id", "written"),
    [("anthropic/long", 5), ("google/gemini-x", 3 + 5)],
    ids=["replaces-input", "storage-only"],
)
def test_openrouter_hour_prices_cover_cache_writes(model_id, written, monkeypatch):
    cheap = {**_BASE_PRICES, "input_cache_write": "0.000002"}
    dear = {**_DEARER, "input_cache_write": "0.000005"}
    listing = _hourly(cheap, _window(0, 1200, cheap), _window(1200, 0, dear))

    model = _openrouter_priced(monkeypatch, listing, model_id)

    assert model["cache_write_input_cost_per_million"] == pytest.approx(written)
    (tier,) = model["pricing_tiers"]
    assert tier["cache_write_input_cost_per_million"] == pytest.approx(written)


def test_openrouter_hour_and_size_prices_combine(monkeypatch):
    # The long prompt's own input price is below the dearest hour's.
    listing = _hourly(
        _BASE_PRICES,
        _window(0, 1200, _BASE_PRICES),
        _window(1200, 0, _DEARER),
        {"min_prompt_tokens": 100, "completion": "0.000008"},
        {"min_prompt_tokens": 200, "prompt": "0.000002"},
    )

    model = _openrouter_priced(monkeypatch, listing)

    assert model["pricing_tiers"] == [
        pytest.approx(tier)
        for tier in (
            _tier(100, 3, 4, cached_input_cost_per_million=3),
            _tier(200, 3, 8, cached_input_cost_per_million=3),
            _tier(None, 3, 4, cached_input_cost_per_million=3),
        )
    ]


_FIRST_HALF = _window(0, 1200, _BASE_PRICES)
_SECOND_HALF = _window(1200, 0, _DEARER)


@pytest.mark.parametrize(
    "overrides",
    [
        [_SECOND_HALF],
        [_FIRST_HALF, _SECOND_HALF, _window(0, 100, _DEARER)],
        [_window("00:00", "12:00", _BASE_PRICES), _SECOND_HALF],
        [_window(0, 1160, _BASE_PRICES), _window(1160, 0, _DEARER)],
        [_window(0, 2500, _BASE_PRICES), _SECOND_HALF],
        [_window(0.0, 1200, _BASE_PRICES), _SECOND_HALF],
        [{"utc_start": 0, **_BASE_PRICES}],
        [{"utc_end": 0, **_BASE_PRICES}],
        [{"utc_days": [*_WEEKDAYS, *_WEEKEND, "holiday"], **_BASE_PRICES}],
        [{"utc_days": [1, 2, 3, 4, 5, 6, 7], **_BASE_PRICES}],
        [{"utc_days": [["monday"]], **_BASE_PRICES}],
        [{"utc_days": "monday", **_BASE_PRICES}],
        [_window(0, 1200, {"prompt": "0.000001"}), _SECOND_HALF],
        [_window(0, 1200, {**_BASE_PRICES, "prompt": "-1"}), _SECOND_HALF],
        [_window(0, 1200, {**_BASE_PRICES, "completion": None}), _SECOND_HALF],
        [
            _window(0, 1200, {**_BASE_PRICES, "request": "0"}),
            _window(1200, 0, {**_DEARER, "request": "0"}),
        ],
        [{"min_prompt_tokens": 10, **_SECOND_HALF}, _FIRST_HALF, _SECOND_HALF],
    ],
    ids=[
        "gap",
        "more-than-a-week",
        "text-clock",
        "minutes-over-59",
        "after-midnight",
        "fraction",
        "start-only",
        "end-only",
        "unknown-day",
        "numbered-days",
        "nested-day",
        "days-not-a-list",
        "missing-price",
        "negative-price",
        "null-price",
        "request-fee-the-listing-lacks",
        "hour-and-size",
    ],
)
def test_openrouter_unreadable_hour_price_is_unknown(overrides, monkeypatch):
    model = _openrouter_priced(monkeypatch, {**_BASE_PRICES, "overrides": overrides})

    assert "input_cost_per_million" not in model
    assert "output_cost_per_million" not in model
    assert "pricing_tiers" not in model


@pytest.mark.parametrize(
    "overrides",
    [
        [
            _window(0, 1300, _BASE_PRICES),
            _window(1200, 1800, _BASE_PRICES),
            _window(1900, 0, _DEARER),
        ],
        [
            _window(2200, 200, _BASE_PRICES),
            _window(100, 1000, _BASE_PRICES),
            _window(1100, 2200, _DEARER),
        ],
        [
            # Monday 00:00-02:00 is listed twice, Saturday 00:00-02:00 not at all.
            _window(2200, 200, _BASE_PRICES, _WEEKDAYS),
            _window(200, 2200, _DEARER, _WEEKDAYS[1:]),
            _window(0, 2200, _DEARER, ["monday"]),
            _window(200, 0, _BASE_PRICES, ["saturday"]),
            {"utc_days": ["sunday"], **_DEARER},
        ],
    ],
    ids=["within-a-day", "over-midnight", "day-limited-past-midnight"],
)
def test_openrouter_overlap_with_an_equal_gap_is_unknown(overrides, monkeypatch):
    # The entries' minutes total one week, yet some minutes have no price.
    model = _openrouter_priced(monkeypatch, {**_BASE_PRICES, "overrides": overrides})

    assert "input_cost_per_million" not in model
    assert "output_cost_per_million" not in model
    assert "pricing_tiers" not in model


@pytest.mark.parametrize("charge", ["request", "web_search", "internal_reasoning"])
def test_openrouter_request_fee_in_one_hour_is_unknown(charge, monkeypatch):
    free = {**_BASE_PRICES, charge: "0"}
    listing = _hourly(
        free,
        _window(0, 1200, free),
        _window(1200, 0, {**free, charge: "0.01"}),
    )

    model = _openrouter_priced(monkeypatch, listing)

    assert "input_cost_per_million" not in model


@pytest.mark.parametrize(
    ("pricing", "rates"),
    [
        (_BASE_PRICES, (1, 2)),
        ({**_BASE_PRICES, "overrides": []}, (1, 2)),
        ({"prompt": "-1", "completion": "-1"}, (None, None)),
        ({"prompt": "0.000001"}, (1, None)),
    ],
)
def test_openrouter_model_without_size_prices_is_unchanged(pricing, rates, monkeypatch):
    model = _openrouter_priced(monkeypatch, pricing)

    assert "pricing_tiers" not in model
    assert (
        model.get("input_cost_per_million"),
        model.get("output_cost_per_million"),
    ) == rates


_WRITE = "cache_write_input_cost_per_million"


@pytest.mark.parametrize(
    ("pricing", "base", "tiers"),
    [
        ({"input_cache_write": "0.00000125"}, 1.25, []),
        (
            {
                "input_cache_write": "0.00000125",
                "overrides": [
                    {
                        "min_prompt_tokens": 100,
                        "input_cache_write": "0.000005",
                        **_DEARER,
                    }
                ],
            },
            1.25,
            [1.25, 5],
        ),
        # A size entry without a write price keeps the base one, never below input.
        (
            {
                "input_cache_write": "0.00000125",
                "overrides": [{"min_prompt_tokens": 100, **_DEARER}],
            },
            1.25,
            [1.25, 3],
        ),
    ],
    ids=["base-only", "with-sizes", "size-without-write-price"],
)
def test_openrouter_dearer_write_rate_is_read(pricing, base, tiers, monkeypatch):
    model = _openrouter_priced(monkeypatch, {**_BASE_PRICES, **pricing})

    assert model[_WRITE] == pytest.approx(base)
    assert [tier[_WRITE] for tier in model.get("pricing_tiers", [])] == pytest.approx(
        tiers
    )


@pytest.mark.parametrize(
    "written",
    [
        {"input_cache_write": "0.000001"},
        {"input_cache_write": "0.0000001"},
        {"input_cache_write": None},
        {},
    ],
    ids=["equal", "lower", "null", "absent"],
)
def test_openrouter_write_rate_not_above_input_adds_no_key(written, monkeypatch):
    sizes = [{"min_prompt_tokens": 100, **_DEARER}]
    model = _openrouter_priced(
        monkeypatch, {**_BASE_PRICES, **written, "overrides": sizes}
    )

    assert model["input_cost_per_million"] == 1
    assert _WRITE not in model
    assert not any(_WRITE in tier for tier in model["pricing_tiers"])


@pytest.mark.parametrize("model_id", ["google/gemini-x", "~google/gemini-x-latest"])
@pytest.mark.parametrize(
    ("pricing", "base", "tiers"),
    [
        ({"input_cache_write": "0.000000375"}, 1.375, []),
        # Storage can cost more than input on a cheap model.
        ({"input_cache_write": "0.000005"}, 6, []),
        (
            {
                "input_cache_write": "0.000000375",
                "overrides": [{"min_prompt_tokens": 100, **_DEARER}],
            },
            1.375,
            [1.375, 3.375],
        ),
        (
            {
                "input_cache_write": "0.000000375",
                "overrides": [
                    {
                        "min_prompt_tokens": 100,
                        "input_cache_write": "0.000001",
                        **_DEARER,
                    }
                ],
            },
            1.375,
            [1.375, 4],
        ),
    ],
    ids=["base", "above-input", "with-size", "size-with-write-price"],
)
def test_openrouter_gemini_write_rate_adds_input(
    model_id, pricing, base, tiers, monkeypatch
):
    model = _openrouter_priced(monkeypatch, {**_BASE_PRICES, **pricing}, model_id)

    assert model[_WRITE] == pytest.approx(base)
    assert [tier[_WRITE] for tier in model.get("pricing_tiers", [])] == pytest.approx(
        tiers
    )


@pytest.mark.parametrize(
    "written",
    [{"input_cache_write": "0"}, {"input_cache_write": None}, {}],
    ids=["zero", "null", "absent"],
)
def test_openrouter_gemini_without_a_write_price_adds_no_key(written, monkeypatch):
    sizes = [{"min_prompt_tokens": 100, **_DEARER}]
    model = _openrouter_priced(
        monkeypatch,
        {**_BASE_PRICES, **written, "overrides": sizes},
        "google/gemini-x",
    )

    assert _WRITE not in model
    assert not any(_WRITE in tier for tier in model["pricing_tiers"])


@pytest.mark.parametrize("model_id", ["google/gemma-x", "google/lyria-x", "vendor/x"])
def test_openrouter_write_rate_below_input_is_unchanged_for_others(
    model_id, monkeypatch
):
    model = _openrouter_priced(
        monkeypatch,
        {**_BASE_PRICES, "input_cache_write": "0.000000375"},
        model_id,
    )

    assert _WRITE not in model


@pytest.mark.parametrize("price", ["free", "-1", "NaN"])
@pytest.mark.parametrize("at_size", [False, True], ids=["base", "size"])
def test_openrouter_unreadable_write_rate_gives_no_price(price, at_size, monkeypatch):
    entry = {"input_cache_write": price}
    if at_size:
        # With a base write price, the entry's is a price and not a condition.
        sizes = [{"min_prompt_tokens": 100, **entry}]
        entry = {"input_cache_write": "0.000001", "overrides": sizes}

    model = _openrouter_priced(monkeypatch, {**_BASE_PRICES, **entry})

    assert "input_cost_per_million" not in model
    assert "output_cost_per_million" not in model
    assert "pricing_tiers" not in model


@pytest.mark.parametrize("charge", ["web_search", "internal_reasoning"])
def test_openrouter_extra_fee_by_prompt_size(monkeypatch, charge):
    pricing = {
        **_BASE_PRICES,
        charge: "0",
        "overrides": [{"min_prompt_tokens": 500, charge: "0.001"}],
    }
    model = _openrouter_priced(monkeypatch, pricing)
    assert "input_cost_per_million" not in model
    assert "output_cost_per_million" not in model
