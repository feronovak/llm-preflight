"""Deterministic contracts for the native Meta Model API (Muse) provider."""

import json
import re
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

from llm_preflight.catalog import discover_models
from llm_preflight.cli import main
from llm_preflight.client import create_client, validate_native_request_options
from llm_preflight.compare import replay_config
from llm_preflight.pricing import (
    PUBLIC_PRICING,
    PUBLIC_PRICING_SOURCES,
    apply_public_pricing,
    estimate_sample_cost,
)
from llm_preflight.redaction import redact_secrets
from llm_preflight.retirements import retirement_verdict
from llm_preflight.source_audit import audit_source, audit_source_text

PRICING_PAGE = "https://dev.meta.ai/docs/pricing-rate-limits"
STANDARD_IDS = (
    "muse-wonder-1.0",
    "muse-spark-1.3",
    "muse-spark-1.2",
    "muse-spark-1.1",
    "muse-ember-1.0",
    "muse-ember-1.1",
)
CONTRIBUTOR_IDS = ("muse-spark-1.3-contributor", "muse-spark-1.2-contributor")


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )


class Stream:
    def __init__(self, events):
        self.events = events

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def readline(self, size=-1):
        self._lines = getattr(self, "_lines", None) or iter(self)
        return next(self._lines, b"")

    def __iter__(self):
        return iter(
            [f"data: {json.dumps(event)}\n\n".encode() for event in self.events]
        )


def run_once(monkeypatch, model, options=None):
    captured = []

    def transport(request, timeout):
        captured.append(request)
        return Stream(
            [
                {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 1000,
                        "completion_tokens": 10,
                        "prompt_tokens_details": {"cached_tokens": 400},
                    },
                },
            ]
        )

    monkeypatch.setattr("llm_preflight.client.open_public_url", transport)
    client = create_client({"provider": "meta", "model": model}, 10)
    sample = client.run(
        "hi", {"retry": {"max_attempts": 1}, "max_output_tokens": 64, **(options or {})}
    )
    return sample, captured


def test_meta_defaults_url_and_key_env(monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY", "LLM_1_fixturekeyvalue")
    sample, captured = run_once(monkeypatch, "muse-spark-1.3")
    assert sample["ok"] is True
    assert captured[0].full_url == "https://api.meta.ai/v1/chat/completions"
    assert captured[0].get_header("Authorization") == "Bearer LLM_1_fixturekeyvalue"


def test_meta_sends_max_completion_tokens(monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY", "LLM_1_fixturekeyvalue")
    _, captured = run_once(monkeypatch, "muse-spark-1.3")
    body = json.loads(captured[0].data)
    assert body["max_completion_tokens"] == 64
    assert "max_tokens" not in body
    assert body["model"] == "muse-spark-1.3"


@pytest.mark.parametrize(
    "provider_options",
    [
        {"stop": ["x"]},
        {"n": 2},
        {"n": 0},
        {"n": True},
        {"logprobs": True},
        {"presence_penalty": 0.1},
        {"frequency_penalty": 0.1},
        {"reasoning_effort": "none"},
        {"web_search": {}},
    ],
)
def test_meta_rejects_unsupported_request_options(provider_options):
    model = {"provider": "meta", "model": "muse-spark-1.3"}
    with pytest.raises(ValueError, match="meta|hosted retrieval"):
        validate_native_request_options(
            model, {"provider_options": {"meta": provider_options}}
        )


def test_meta_rejects_image_input():
    model = {"provider": "meta", "model": "muse-spark-1.3"}
    with pytest.raises(ValueError, match="text only"):
        validate_native_request_options(model, {"input_images": [{"data": "x"}]})


def test_meta_accepts_supported_options():
    model = {"provider": "meta", "model": "muse-spark-1.3"}
    validate_native_request_options(
        model,
        {"provider_options": {"meta": {"n": 1, "reasoning_effort": "high"}}},
    )


def test_meta_requires_max_completion_tokens_parameter():
    with pytest.raises(ValueError, match="max_completion_tokens"):
        create_client(
            {
                "provider": "meta",
                "model": "muse-spark-1.3",
                "max_tokens_parameter": "max_tokens",
            },
            10,
        )


@pytest.mark.parametrize("model_id", STANDARD_IDS)
def test_meta_standard_rows_are_official_snapshots(model_id):
    priced = apply_public_pricing({"provider": "meta", "model": model_id})
    assert priced["pricing_metadata"]["source"] == "official snapshot"
    assert PUBLIC_PRICING_SOURCES[("meta", model_id)] == PRICING_PAGE


@pytest.mark.parametrize(
    "model_id,rates",
    [
        ("muse-wonder-1.0", (4.0, 20.0, 0.2)),
        ("muse-spark-1.3", (1.25, 4.25, 0.15)),
        ("muse-spark-1.2", (1.25, 4.25, 0.15)),
        ("muse-spark-1.1", (1.25, 4.25, 0.15)),
        ("muse-ember-1.0", (0.1, 0.5, 0.004)),
        ("muse-ember-1.1", (0.07, 0.35, 0.002)),
    ],
)
def test_meta_rates(model_id, rates):
    priced = apply_public_pricing({"provider": "meta", "model": model_id})
    assert (
        priced["input_cost_per_million"],
        priced["output_cost_per_million"],
        priced["cached_input_cost_per_million"],
    ) == rates
    assert "cache_write_input_cost_per_million" not in priced


@pytest.mark.parametrize("model_id", CONTRIBUTOR_IDS)
def test_meta_contributor_ids_have_no_price(model_id):
    assert ("meta", model_id) not in PUBLIC_PRICING
    priced = apply_public_pricing({"provider": "meta", "model": model_id})
    assert "input_cost_per_million" not in priced
    assert "pricing_metadata" not in priced
    assert (
        estimate_sample_cost({"input_tokens": 10, "output_tokens": 1}, priced) is None
    )


def test_meta_price_only_on_api_meta_ai():
    priced = apply_public_pricing(
        {
            "provider": "meta",
            "model": "muse-spark-1.3",
            "base_url": "https://proxy.example.com/v1",
        }
    )
    assert "input_cost_per_million" not in priced
    assert priced["pricing_metadata"] == {"source": "unknown"}


def test_meta_ember_tier_whole_request():
    model = apply_public_pricing({"provider": "meta", "model": "muse-ember-1.0"})
    low = estimate_sample_cost({"input_tokens": 200_000, "output_tokens": 1000}, model)
    high = estimate_sample_cost({"input_tokens": 200_001, "output_tokens": 1000}, model)
    assert low == pytest.approx(200_000 * 0.1 / 1e6 + 1000 * 0.5 / 1e6)
    # Over 200K, the whole request bills at the long-context rate.
    assert high == pytest.approx(200_001 * 0.3 / 1e6 + 1000 * 1.5 / 1e6)


@pytest.mark.parametrize("input_tokens", [200_000, 200_001])
def test_meta_ember_1_1_has_no_long_context_tier(input_tokens):
    model = apply_public_pricing({"provider": "meta", "model": "muse-ember-1.1"})
    cost = estimate_sample_cost(
        {"input_tokens": input_tokens, "output_tokens": 1000}, model
    )
    assert cost == pytest.approx(input_tokens * 0.07 / 1e6 + 1000 * 0.35 / 1e6)


@pytest.mark.parametrize("day", [9, 15, 16, 17])
def test_meta_ember_1_1_is_never_free(monkeypatch, day):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, day, tzinfo=tz)

    monkeypatch.setattr("llm_preflight.pricing.datetime", FixedDatetime)
    priced = apply_public_pricing({"provider": "meta", "model": "muse-ember-1.1"})
    assert (
        priced["input_cost_per_million"],
        priced["output_cost_per_million"],
        priced["cached_input_cost_per_million"],
    ) == (0.07, 0.35, 0.002)


def test_meta_cached_read_priced_and_cache_write_unknown():
    model = apply_public_pricing({"provider": "meta", "model": "muse-spark-1.3"})
    read = estimate_sample_cost(
        {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 0}, model
    )
    assert read == pytest.approx((600 * 1.25 + 400 * 0.15) / 1e6)
    assert (
        estimate_sample_cost(
            {"input_tokens": 1000, "cache_write_input_tokens": 100, "output_tokens": 0},
            model,
        )
        is None
    )


def test_openrouter_muse_stays_routed():
    assert ("openrouter", "meta/muse-spark-1.3") not in PUBLIC_PRICING
    priced = apply_public_pricing(
        {"provider": "openrouter", "model": "meta/muse-spark-1.3"}
    )
    assert (priced.get("pricing_metadata") or {}).get("source") != "official snapshot"
    assert "input_cost_per_million" not in priced


def test_audit_source_finds_muse_ids(tmp_path):
    (tmp_path / "app.py").write_text(
        'native = "muse-spark-1.3"\nrouted = "meta/muse-ember-1.0"\n'
    )
    report = audit_source(tmp_path)
    assert [r["model"] for r in report["references"]] == [
        "muse-spark-1.3",
        "meta/muse-ember-1.0",
    ]
    assert all(r["provider"] == "meta" for r in report["references"])
    assert report["references"][0]["status"] == "pricing_known"


def test_catalog_discovery_for_meta(monkeypatch):
    seen = []

    def metadata(url, key_env, headers):
        seen.append((url, key_env))
        return {
            "data": [
                {"id": "muse-spark-1.3", "created": 1},
                {"id": "muse-ember-1.1", "created": 3},
                {"id": "something-else", "created": 2},
            ]
        }

    monkeypatch.setattr("llm_preflight.catalog._get_json", metadata)
    rows = discover_models({"provider": "meta", "include": "^muse-", "limit": 5})
    assert seen == [("https://api.meta.ai/v1/models", "MODEL_API_KEY")]
    assert {r["model"]: r["catalog_type"] for r in rows} == {
        "muse-spark-1.3": "text-candidate",
        "muse-ember-1.1": "text-candidate",
    }


def test_catalog_watch_meta_preset(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "catalog", "init", str(workspace), "--providers", "meta"],
    )
    main()
    watch = json.loads((workspace / "watch.json").read_text())
    assert watch["discovery"] == [
        {"provider": "meta", "include": "^muse-", "limit": 20}
    ]


@pytest.mark.parametrize(
    "name", ["LLM_GATEWAY_PRODUCTION_KEY", "LLM_PREFLIGHT_ANTHROPIC_KEY"]
)
def test_redaction_keeps_llm_prefixed_variable_names(name):
    assert redact_secrets(f"api_key_env {name}") == f"api_key_env {name}"


def test_redaction_masks_llm_prefixed_key():
    key = "LLM_12_" + "a1B2c3D4" * 3
    assert redact_secrets(f"bad key {key} rejected") == "bad key [REDACTED] rejected"
    assert re.search("LLM_", redact_secrets("LLM_ is a prefix")) is not None


def test_init_interactive_writes_a_meta_starter(tmp_path, monkeypatch):
    path = tmp_path / "meta.json"
    answers = iter([str(path), "meta", "muse-spark-1.3", "MODEL_API_KEY", ""])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "init", "--template", "provider", "--interactive"],
    )
    main()
    assert json.loads(path.read_text())["models"] == [
        {
            "name": "meta-muse-spark-1.3",
            "provider": "meta",
            "model": "muse-spark-1.3",
            "api_key_env": "MODEL_API_KEY",  # pragma: allowlist secret
        }
    ]


META_ROUTE = "https://api.meta.ai/v1"
MASKED_META_ROUTE = "https://api.meta.ai/[REDACTED]"


def saved_result(tmp_path, source_routes, provider="openai_compatible"):
    """A result file holding a masked `api.meta.ai` route, and its source config."""
    entry = {"provider": provider, "model": "muse-spark-1.3"}
    source = tmp_path / "benchmark.json"
    source.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [{**entry, "base_url": route} for route in source_routes],
            }
        )
    )
    row = {**entry, "base_url": MASKED_META_ROUTE}
    result = {
        "source_config": {"prompt": "hi", "models": [row]},
        "source_config_path": str(source),
        "models": [{**row, "summary": {"failed": 0}}],
        "settings": {},
    }
    path = tmp_path / "run.json"
    path.write_text(json.dumps(result))
    return path


def replayed_route(monkeypatch, path):
    seen = []

    def stop(config, **kwargs):
        seen.append(config)
        raise SystemExit(0)

    monkeypatch.setattr("llm_preflight.runner.run_benchmark", stop)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--replay", str(path), "--no-env-file"]
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    return seen[0]["models"][0]["base_url"]


@pytest.mark.usefixtures("own_results")
def test_replay_restores_a_meta_route_saved_masked(tmp_path, monkeypatch):
    path = saved_result(tmp_path, [META_ROUTE])
    assert replayed_route(monkeypatch, path) == META_ROUTE


def test_models_approve_restores_a_meta_route_saved_masked(tmp_path, monkeypatch):
    path = saved_result(tmp_path, [META_ROUTE])
    approved = tmp_path / "approved.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "models",
            "approve",
            "openai_compatible:muse-spark-1.3",
            "--from",
            str(path),
            "--approved",
            str(approved),
        ],
    )
    main()
    assert json.loads(approved.read_text())["models"][0]["base_url"] == META_ROUTE


def test_replay_refuses_a_masked_meta_route_that_two_routes_match(tmp_path):
    path = saved_result(tmp_path, [META_ROUTE, "https://api.meta.ai/other"])
    result = json.loads(path.read_text())
    source = json.loads((tmp_path / "benchmark.json").read_text())
    with pytest.raises(ValueError, match="several routes in the source config"):
        replay_config(result, source)


def test_replay_of_a_native_meta_override_ignores_the_default_route(tmp_path):
    path = saved_result(tmp_path, ["https://api.meta.ai/other"], provider="meta")
    result = json.loads(path.read_text())
    source = json.loads((tmp_path / "benchmark.json").read_text())
    config = replay_config(result, source)
    assert config["models"][0]["base_url"] == "https://api.meta.ai/other"


@pytest.mark.parametrize("model_id", CONTRIBUTOR_IDS)
def test_meta_contributor_ids_retire_on_2026_12_16(model_id):
    standard = model_id.removesuffix("-contributor")
    before = retirement_verdict("meta", model_id, date(2026, 12, 15))
    assert before["status"] == "retiring"
    assert before["decision"] == "inconclusive"
    after = retirement_verdict("meta", model_id, date(2026, 12, 16))
    assert (after["status"], after["decision"]) == ("retired", "fail")
    assert after["retirement_date"] == "2026-12-16"
    assert after["replacement"] == standard
    assert after["source_url"] == PRICING_PAGE
    assert f"--models meta:{model_id},meta:{standard}" in after["next_command"]


@pytest.mark.parametrize(
    "model_id", ["MUSE-SPARK-1.2-CONTRIBUTOR", "meta/muse-spark-1.2-contributor"]
)
def test_meta_contributor_verdict_ignores_case_and_meta_prefix(model_id):
    verdict = retirement_verdict("meta", model_id, date(2026, 12, 16))
    assert verdict["status"] == "retired"
    assert verdict["replacement"] == "muse-spark-1.2"


@pytest.mark.parametrize("model_id", STANDARD_IDS)
def test_meta_standard_ids_have_no_retirement_row(model_id):
    verdict = retirement_verdict("meta", model_id, date(2026, 12, 16))
    assert verdict["status"] == "unknown"


def test_meta_audit_source_reports_retired_contributor_id():
    report = audit_source_text(
        Path("app.py"),
        'm = "muse-spark-1.3-contributor"',
        today=date(2026, 12, 16),
    )
    reference = report["references"][0]
    assert reference["retirement"]["status"] == "retired"
    assert reference["status"] == "pricing_unknown"
