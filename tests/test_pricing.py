import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from llm_preflight import cli
from llm_preflight.catalog import discover_models, resolve_models
from llm_preflight.model_data import BUNDLED_PRICES, BUNDLED_REQUEST_LISTS
from llm_preflight.plan import estimate_budget
from llm_preflight.pricing import (
    PUBLIC_PRICING,
    PUBLIC_PRICING_SOURCES,
    apply_live_catalog_pricing,
    apply_public_pricing,
    cache_writes_unread,
    drops_owner_price,
    estimate_sample_cost,
    lacks_rate_for_possible_write,
    owner_price_warnings,
    pricing_check_passes,
    pricing_coverage_report,
    pricing_freshness_report,
    resolve_pricing,
    sample_cost_evidence,
    sets_write_rate,
)


def test_live_catalog_pricing_preserves_overrides_and_marks_live_prices():
    models, changes = apply_live_catalog_pricing(
        [
            {
                "provider": "openrouter",
                "model": "a",
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {"source": "live catalog"},
            },
            {
                "provider": "openrouter",
                "model": "b",
                "input_cost_per_million": 9,
                "output_cost_per_million": 9,
                "pricing_metadata": {"source": "user override"},
            },
        ],
        [
            {
                "provider": "openrouter",
                "model": "a",
                "input_cost_per_million": 3,
                "output_cost_per_million": 4,
            },
            {
                "provider": "openrouter",
                "model": "b",
                "input_cost_per_million": 1,
                "output_cost_per_million": 1,
            },
        ],
        today=date(2026, 8, 2),
    )
    assert models[0]["pricing_metadata"]["source"] == "live catalog"
    assert models[0]["input_cost_per_million"] == 3
    assert models[1]["input_cost_per_million"] == 9
    assert changes == [
        {"provider": "openrouter", "model": "a", "before": (1, 2), "after": (3, 4)}
    ]


def test_resolve_pricing_returns_a_stable_ledger_for_the_costing_models():
    resolution = resolve_pricing([{"provider": "openai", "model": "gpt-5.4-mini"}])

    assert resolution["models"][0]["input_cost_per_million"] == 0.75
    assert resolution["ledger"][0]["source"] == "official snapshot"
    assert len(resolution["fingerprint"]) == 64
    assert (
        resolution["fingerprint"]
        == resolve_pricing([{"provider": "openai", "model": "gpt-5.4-mini"}])[
            "fingerprint"
        ]
    )


def test_public_pricing_marks_user_overrides():
    model = apply_public_pricing(
        {
            "provider": "openai",
            "model": "gpt-4.1",
            "input_cost_per_million": 99,
            "output_cost_per_million": 100,
        }
    )

    assert model["pricing_metadata"] == {"source": "user override"}


def test_public_pricing_marks_official_snapshot():
    model = apply_public_pricing({"provider": "openai", "model": "gpt-5.4-mini"})

    assert model["pricing_metadata"]["source"] == "official snapshot"
    assert model["pricing_metadata"]["confidence"] == "official"
    assert model["pricing_metadata"]["source_url"] == (
        "https://developers.openai.com/api/docs/models/gpt-5.4-mini"
    )


def test_sonnet_5_5_has_bundled_pricing_for_cost_checks():
    model = apply_public_pricing(
        {"provider": "anthropic", "model": "claude-sonnet-5-5"}
    )

    assert model["input_cost_per_million"] == 2.0
    assert model["output_cost_per_million"] == 10.0
    assert model["cached_input_cost_per_million"] == 0.1
    assert model["pricing_metadata"]["as_of"] == "2026-12-23"
    assert model["pricing_metadata"]["source"] == "official snapshot"
    assert model["pricing_metadata"]["source_url"] == (
        "https://platform.claude.com/docs/en/models/sonnet-5-5/overview"
    )
    assert estimate_sample_cost(
        {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 20},
        model,
    ) == pytest.approx(0.00068)


def test_haiku_5_5_has_bundled_pricing_for_cost_checks():
    model = apply_public_pricing({"provider": "anthropic", "model": "claude-haiku-5-5"})

    assert model["input_cost_per_million"] == 0.1
    assert model["output_cost_per_million"] == 0.5
    assert model["cached_input_cost_per_million"] == 0.01
    assert model["pricing_metadata"] == {
        "source": "official snapshot",
        "confidence": "official",
        "as_of": "2026-12-23",
        "source_url": "https://platform.claude.com/docs/en/models/haiku-5-5/overview",
    }


@pytest.mark.parametrize(
    ("input_tokens", "cached_tokens", "expected_cost"),
    [
        (99_999, 0, 0.0104999),
        (100_000, 0, 0.0105),
        (100_001, 0, 0.0525005),
        (100_000, 90_000, 0.0024),
        (100_001, 90_000, 0.0120005),
    ],
)
def test_haiku_5_5_prices_total_input_and_cached_reads(
    input_tokens, cached_tokens, expected_cost
):
    model = apply_public_pricing({"provider": "anthropic", "model": "claude-haiku-5-5"})

    assert estimate_sample_cost(
        {
            "input_tokens": input_tokens,
            "cached_input_tokens": cached_tokens,
            "output_tokens": 1000,
        },
        model,
    ) == pytest.approx(expected_cost)


def test_sonnet_5_5_refreshes_persisted_cache_pricing_without_overwriting_user_rates():
    persisted = {
        "provider": "anthropic",
        "model": "claude-sonnet-5-5",
        "input_cost_per_million": 2,
        "output_cost_per_million": 10,
        "cached_input_cost_per_million": 0.2,
        "pricing_metadata": {"source": "official snapshot", "as_of": "2026-09-28"},
    }

    assert apply_public_pricing(persisted)["cached_input_cost_per_million"] == 0.1
    override = {**persisted, "pricing_metadata": {"source": "user override"}}
    assert apply_public_pricing(override) == override


def test_observed_direct_provider_routes_have_bundled_prices_or_reviewed_redirects():
    from llm_preflight.pricing import PUBLIC_PRICING

    study = Path("docs/guides/observed-model-comparison.md").read_text()
    providers = {
        "OpenAI": "openai",
        "Anthropic": "anthropic",
        "Gemini": "gemini",
        "xAI": "xai",
    }
    direct_rows = re.findall(
        r"^\| (OpenAI|Anthropic|Gemini|xAI) \| `([^`]+)` \|",
        study,
        re.MULTILINE,
    )

    assert direct_rows
    from llm_preflight.retirements import GEMINI_MODEL_REDIRECTS

    historical = {(providers[provider], model) for provider, model in direct_rows}
    redirects = {("gemini", model) for model in GEMINI_MODEL_REDIRECTS}
    assert historical - PUBLIC_PRICING.keys() == {("gemini", "gemini-3.5-flash")}
    assert historical <= PUBLIC_PRICING.keys() | redirects
    assert all(
        ("gemini", target) in PUBLIC_PRICING
        for target in GEMINI_MODEL_REDIRECTS.values()
    )


def test_gemini_3_1_pricing_has_cache_and_long_context_tiers():
    model = apply_public_pricing(
        {"provider": "gemini", "model": "gemini-3.1-pro-preview"}
    )

    assert model["cached_input_cost_per_million"] == 0.2
    assert model["pricing_tiers"][1] == {
        "input_cost_per_million": 4.0,
        "output_cost_per_million": 18.0,
        "cached_input_cost_per_million": 0.4,
    }


@pytest.mark.parametrize(
    ("model_id", "short_cached", "long_cached", "long_input", "long_output"),
    [
        ("gpt-5.6-luna", 0.02, 0.04, 0.4, 1.8),
        ("gpt-5.6-terra", 0.2, 0.4, 4.0, 18.0),
        ("gpt-5.6-sol", 0.5, 1.0, 10.0, 45.0),
    ],
)
def test_gpt_5_6_pricing_has_cache_and_long_context_tiers(
    model_id, short_cached, long_cached, long_input, long_output
):
    model = apply_public_pricing({"provider": "openai", "model": model_id})

    assert model["cached_input_cost_per_million"] == short_cached
    assert model["pricing_tiers"][1] == {
        "input_cost_per_million": long_input,
        "output_cost_per_million": long_output,
        "cached_input_cost_per_million": long_cached,
        "cache_write_input_cost_per_million": long_input * 1.25,
    }


@pytest.mark.parametrize(
    ("model_id", "short_input", "short_output"),
    [
        ("grok-4.3", 1.25, 2.5),
        ("grok-4.20-0309-reasoning", 1.25, 2.5),
        ("grok-4.20-0309-non-reasoning", 1.25, 2.5),
        ("grok-4.20-multi-agent-0309", 1.25, 2.5),
        ("grok-4.5", 2.0, 6.0),
        ("grok-4.6", 2.0, 6.0),
        ("grok-4.7", 2.0, 6.0),
    ],
)
def test_grok_long_context_rate_starts_at_200000_tokens(
    model_id, short_input, short_output
):
    model = apply_public_pricing({"provider": "xai", "model": model_id})
    assert estimate_sample_cost(
        {"input_tokens": 199_999, "output_tokens": 100}, model
    ) == pytest.approx((199_999 * short_input + 100 * short_output) / 1_000_000)
    assert estimate_sample_cost(
        {"input_tokens": 200_000, "output_tokens": 100}, model
    ) == pytest.approx((200_000 * short_input + 100 * short_output) * 2 / 1_000_000)


@pytest.mark.parametrize(
    ("model_id", "short_rates", "long_rates"),
    [
        ("grok-4.3", (1.25, 0.2, 2.5), (2.5, 0.4, 5.0)),
        ("grok-4.20-0309-reasoning", (1.25, 0.2, 2.5), (2.5, 0.4, 5.0)),
        ("grok-4.20-0309-non-reasoning", (1.25, 0.2, 2.5), (2.5, 0.4, 5.0)),
        ("grok-4.20-multi-agent-0309", (1.25, 0.2, 2.5), (2.5, 0.4, 5.0)),
        ("grok-4.5", (2.0, 0.3, 6.0), (4.0, 0.6, 12.0)),
        ("grok-4.6", (2.0, 0.5, 6.0), (4.0, 1.0, 12.0)),
        ("grok-4.7", (2.0, 0.5, 6.0), (4.0, 1.0, 12.0)),
    ],
)
def test_grok_long_context_tier_counts_cached_prompt_tokens(
    model_id, short_rates, long_rates
):
    model = apply_public_pricing({"provider": "xai", "model": model_id})

    def cost(input_tokens, rates):
        fresh_rate, cached_rate, output_rate = rates
        fresh = input_tokens - 150_000
        return (
            fresh * fresh_rate + 150_000 * cached_rate + 100 * output_rate
        ) / 1_000_000

    def sample(input_tokens):
        return {
            "input_tokens": input_tokens,
            "cached_input_tokens": 150_000,
            "output_tokens": 100,
        }

    assert estimate_sample_cost(sample(199_999), model) == pytest.approx(
        cost(199_999, short_rates)
    )
    assert estimate_sample_cost(sample(200_000), model) == pytest.approx(
        cost(200_000, long_rates)
    )


@pytest.mark.parametrize(
    "model_id",
    [
        "grok-4.20-0309-reasoning",
        "grok-4.20-0309-non-reasoning",
        "grok-4.20-multi-agent-0309",
    ],
)
def test_grok_4_20_pricing_has_cache_and_long_context_tiers(model_id):
    model = apply_public_pricing({"provider": "xai", "model": model_id})

    assert model["cached_input_cost_per_million"] == 0.2
    assert model["pricing_tiers"][1] == {
        "input_cost_per_million": 2.5,
        "output_cost_per_million": 5.0,
        "cached_input_cost_per_million": 0.4,
    }
    assert PUBLIC_PRICING_SOURCES[("xai", model_id)] == (
        "https://docs.x.ai/developers/pricing"
    )


def test_gpt_6_cyber_pricing_has_cache_write_and_long_context_tiers():
    model = apply_public_pricing({"provider": "openai", "model": "gpt-6-cyber"})

    assert model["cached_input_cost_per_million"] == 2.0
    assert model["cache_write_input_cost_per_million"] == 25.0
    assert model["pricing_tiers"][1]["cache_write_input_cost_per_million"] == 50.0
    assert model["pricing_metadata"]["as_of"] == "2026-12-21"
    short = {"input_tokens": 272_000, "output_tokens": 100}
    long = {"input_tokens": 272_001, "output_tokens": 100}
    assert estimate_sample_cost(short, model) == pytest.approx(
        (272_000 * 20 + 100 * 100) / 1_000_000
    )
    assert estimate_sample_cost(long, model) == pytest.approx(
        (272_001 * 40 + 100 * 150) / 1_000_000
    )
    written = {**short, "cache_write_input_tokens": 1_000}
    assert estimate_sample_cost(written, model) == pytest.approx(
        (271_000 * 20 + 1_000 * 25 + 100 * 100) / 1_000_000
    )
    assert estimate_sample_cost(
        {**long, "cache_write_input_tokens": 1_000}, model
    ) == pytest.approx((271_001 * 40 + 1_000 * 50 + 100 * 150) / 1_000_000)


def test_gpt_6_2_cyber_pricing_has_cache_write_and_long_context_tiers():
    model = apply_public_pricing({"provider": "openai", "model": "gpt-6.2-cyber"})

    assert model["cached_input_cost_per_million"] == 2.0
    assert model["cache_write_input_cost_per_million"] == 50.0
    assert model["pricing_tiers"][1]["cache_write_input_cost_per_million"] == 100.0
    assert model["pricing_metadata"]["as_of"] == "2026-12-22"
    short = {"input_tokens": 272_000, "output_tokens": 100}
    long = {"input_tokens": 272_001, "output_tokens": 100}
    assert estimate_sample_cost(short, model) == pytest.approx(
        (272_000 * 40 + 100 * 200) / 1_000_000
    )
    assert estimate_sample_cost(long, model) == pytest.approx(
        (272_001 * 80 + 100 * 300) / 1_000_000
    )
    assert estimate_sample_cost(
        {**short, "cache_write_input_tokens": 1_000}, model
    ) == pytest.approx((271_000 * 40 + 1_000 * 50 + 100 * 200) / 1_000_000)
    assert estimate_sample_cost(
        {**long, "cache_write_input_tokens": 1_000}, model
    ) == pytest.approx((271_001 * 80 + 1_000 * 100 + 100 * 300) / 1_000_000)
    cached = {**short, "cached_input_tokens": 1_000}
    assert estimate_sample_cost(cached, model) == pytest.approx(
        (271_000 * 40 + 1_000 * 2 + 100 * 200) / 1_000_000
    )


def test_gpt_4_1_nano_prices_cache_reads():
    model = apply_public_pricing({"provider": "openai", "model": "gpt-4.1-nano"})

    assert model["cached_input_cost_per_million"] == 0.025


def test_gpt_5_6_cyber_pricing_is_flat_with_cache_write():
    model = apply_public_pricing({"provider": "openai", "model": "gpt-5.6-cyber"})

    assert model["input_cost_per_million"] == 12.5
    assert model["output_cost_per_million"] == 75.0
    assert model["cached_input_cost_per_million"] == 1.25
    assert model["cache_write_input_cost_per_million"] == 15.625
    assert "pricing_tiers" not in model
    assert PUBLIC_PRICING_SOURCES[("openai", "gpt-5.6-cyber")] == (
        "https://developers.openai.com/api/docs/models/gpt-5.6-cyber"
    )


def test_grok_4_3_pricing_has_cache_and_long_context_tiers():
    model = apply_public_pricing({"provider": "xai", "model": "grok-4.3"})

    assert model["cached_input_cost_per_million"] == 0.2
    assert model["pricing_tiers"][1] == {
        "input_cost_per_million": 2.5,
        "output_cost_per_million": 5.0,
        "cached_input_cost_per_million": 0.4,
    }


def test_tier_only_pricing_counts_as_covered():
    report = pricing_coverage_report(
        [
            {
                "provider": "gemini",
                "model": "tier-only",
                "pricing_tiers": [
                    {
                        "up_to_input_tokens": 200_000,
                        "input_cost_per_million": 2.0,
                        "output_cost_per_million": 12.0,
                    },
                    {
                        "input_cost_per_million": 4.0,
                        "output_cost_per_million": 18.0,
                    },
                ],
                "pricing_metadata": {
                    "source": "official snapshot",
                    "as_of": "2026-08-14",
                },
            }
        ],
        today=date(2026, 8, 14),
    )

    assert report["ok"] is True
    assert report["models"][0]["status"] == "priced"


def test_incomplete_pricing_tier_does_not_count_as_covered():
    report = pricing_coverage_report(
        [
            {
                "provider": "gemini",
                "model": "mixed-tiers",
                "pricing_tiers": [
                    {
                        "up_to_input_tokens": 200_000,
                        "input_cost_per_million": 2.0,
                        "output_cost_per_million": 12.0,
                    },
                    {"output_cost_per_million": 18.0},
                ],
                "pricing_metadata": {
                    "source": "official snapshot",
                    "as_of": "2026-08-14",
                },
            }
        ],
        today=date(2026, 8, 14),
        require_current_pricing=True,
    )

    assert report["models"][0]["status"] == "unknown"
    assert report["enforcement_ok"] is False


def test_gemini_3_1_flash_lite_official_snapshot_pricing():
    model = apply_public_pricing(
        {"provider": "gemini", "model": "gemini-3.1-flash-lite"}
    )

    assert model["input_cost_per_million"] == 0.25
    assert model["output_cost_per_million"] == 1.5
    assert model["cached_input_cost_per_million"] == 0.025
    assert model["pricing_metadata"]["as_of"] == "2026-12-22"


@pytest.mark.parametrize(
    ("model_id", "input_price", "output_price"),
    [
        ("gpt-5.6-luna", 0.2, 1.2),
        ("gpt-5.6-terra", 2.0, 12.0),
        ("gpt-5.6-sol", 5.0, 30.0),
    ],
)
def test_gpt_5_6_official_snapshot_pricing(model_id, input_price, output_price):
    model = apply_public_pricing({"provider": "openai", "model": model_id})

    assert model["input_cost_per_million"] == input_price
    assert model["output_cost_per_million"] == output_price


def test_gpt_6_astra_pricing_has_cache_and_long_context_tiers():
    model = apply_public_pricing({"provider": "openai", "model": "gpt-6-astra"})

    assert model["input_cost_per_million"] == 10.0
    assert model["output_cost_per_million"] == 50.0
    assert model["cached_input_cost_per_million"] == 1.0
    assert model["pricing_tiers"][1] == {
        "input_cost_per_million": 20.0,
        "output_cost_per_million": 75.0,
        "cached_input_cost_per_million": 2.0,
        "cache_write_input_cost_per_million": 25.0,
    }
    assert model["pricing_metadata"]["as_of"] == "2026-12-22"
    assert model["pricing_metadata"]["source_url"] == (
        "https://developers.openai.com/api/docs/models/gpt-6-astra"
    )


def test_gpt_6_sol_and_luna_use_official_short_and_long_context_rates():
    sol = apply_public_pricing({"provider": "openai", "model": "gpt-6-sol"})
    luna = apply_public_pricing({"provider": "openai", "model": "gpt-6-luna"})

    assert sol["input_cost_per_million"] == 2.0
    assert sol["output_cost_per_million"] == 10.0
    assert sol["cached_input_cost_per_million"] == 0.2
    assert sol["pricing_tiers"][1] == {
        "input_cost_per_million": 4.0,
        "output_cost_per_million": 15.0,
        "cached_input_cost_per_million": 0.4,
        "cache_write_input_cost_per_million": 5.0,
    }
    assert luna["input_cost_per_million"] == 0.1
    assert luna["output_cost_per_million"] == 0.5
    assert luna["cached_input_cost_per_million"] == 0.01
    assert luna["pricing_tiers"][1] == {
        "input_cost_per_million": 0.2,
        "output_cost_per_million": 0.75,
        "cached_input_cost_per_million": 0.02,
        "cache_write_input_cost_per_million": 0.25,
    }
    assert sol["pricing_metadata"]["as_of"] == "2026-12-22"


@pytest.mark.parametrize(
    ("input_tokens", "cached_tokens", "expected_cost"),
    [
        (272_000, 0, 1.363),
        (272_001, 0, 2.72451),
        (272_000, 100_000, 0.913),
        (272_001, 100_000, 1.82451),
    ],
)
def test_gpt_5_5_applies_official_full_request_band_and_cached_rates(
    input_tokens, cached_tokens, expected_cost
):
    model = apply_public_pricing({"provider": "openai", "model": "gpt-5.5"})
    assert estimate_sample_cost(
        {
            "input_tokens": input_tokens,
            "cached_input_tokens": cached_tokens,
            "output_tokens": 100,
        },
        model,
    ) == pytest.approx(expected_cost)


def test_gpt_6_1_sol_uses_official_cache_and_long_context_rates():
    model = apply_public_pricing({"provider": "openai", "model": "gpt-6.1-sol"})

    assert model["input_cost_per_million"] == 2.0
    assert model["output_cost_per_million"] == 10.0
    assert model["cached_input_cost_per_million"] == 0.1
    assert model["cache_write_input_cost_per_million"] == 2.5
    assert model["pricing_tiers"] == [
        {
            "up_to_input_tokens": 272_000,
            "input_cost_per_million": 2.0,
            "output_cost_per_million": 10.0,
            "cached_input_cost_per_million": 0.1,
            "cache_write_input_cost_per_million": 2.5,
        },
        {
            "input_cost_per_million": 4.0,
            "output_cost_per_million": 15.0,
            "cached_input_cost_per_million": 0.2,
            "cache_write_input_cost_per_million": 5.0,
        },
    ]
    assert model["pricing_metadata"]["as_of"] == "2026-12-22"
    assert model["pricing_metadata"]["source_url"] == (
        "https://developers.openai.com/api/docs/models/gpt-6.1-sol"
    )


@pytest.mark.parametrize(
    ("input_tokens", "cached", "written", "expected_cost"),
    [
        (272_000, 0, 0, 0.545),
        (272_001, 0, 0, 1.089504),
        (272_000, 100_000, 10_000, 0.36),
        (272_001, 100_000, 10_000, 0.719504),
    ],
)
def test_gpt_6_1_cost_uses_total_input_tier_and_separate_cache_rates(
    input_tokens, cached, written, expected_cost
):
    model = apply_public_pricing({"provider": "openai", "model": "gpt-6.1-sol"})
    sample = {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": written,
        "output_tokens": 100,
    }

    assert estimate_sample_cost(sample, model) == pytest.approx(expected_cost)
    assert (
        resolve_pricing([model])["ledger"][0]["cache_write_input_cost_per_million"]
        == 2.5
    )


@pytest.mark.parametrize(
    "model_id,rates",
    [
        ("gpt-6.2-astra", (8.0, 40.0, 0.4, 10.0, 16.0, 60.0, 0.8, 20.0)),
        ("gpt-6.2-sol", (2.0, 10.0, 0.1, 2.5, 4.0, 15.0, 0.2, 5.0)),
    ],
)
@pytest.mark.parametrize("input_tokens", [272_000, 272_001])
def test_gpt_6_2_tiers_and_cache_rates(model_id, rates, input_tokens):
    inp, out, cached_rate, write_rate, inp2, out2, cached2, write2 = rates
    model = apply_public_pricing({"provider": "openai", "model": model_id})
    sample = {
        "input_tokens": input_tokens,
        "cached_input_tokens": 1_000,
        "cache_write_input_tokens": 2_000,
        "output_tokens": 100,
    }
    long = input_tokens > 272_000
    i, o, c, w = (
        (inp2, out2, cached2, write2) if long else (inp, out, cached_rate, write_rate)
    )
    expected = (
        (input_tokens - 3_000) * i + 1_000 * c + 2_000 * w + 100 * o
    ) / 1_000_000

    assert estimate_sample_cost(sample, model) == pytest.approx(expected)
    assert model["pricing_metadata"]["source_url"] == (
        f"https://developers.openai.com/api/docs/models/{model_id}"
    )


@pytest.mark.parametrize("input_tokens", [272_000, 272_001])
def test_gpt_6_3_astra_tiers_and_cache_rates(input_tokens):
    model = apply_public_pricing({"provider": "openai", "model": "gpt-6.3-astra"})
    sample = {
        "input_tokens": input_tokens,
        "cached_input_tokens": 1_000,
        "cache_write_input_tokens": 2_000,
        "output_tokens": 100,
    }
    i, o, c, w = (
        (16.0, 60.0, 0.8, 20.0) if input_tokens > 272_000 else (8.0, 40.0, 0.4, 10.0)
    )
    expected = (
        (input_tokens - 3_000) * i + 1_000 * c + 2_000 * w + 100 * o
    ) / 1_000_000

    assert estimate_sample_cost(sample, model) == pytest.approx(expected)
    assert model["pricing_metadata"]["source_url"] == (
        "https://developers.openai.com/api/docs/models/gpt-6.3-astra"
    )


@pytest.mark.parametrize("written", [-1, 0.5, True, "10", float("nan"), 51])
def test_invalid_cache_write_usage_cannot_produce_a_cost(written):
    model = apply_public_pricing({"provider": "openai", "model": "gpt-6.1-sol"})

    assert (
        estimate_sample_cost(
            {
                "input_tokens": 100,
                "cached_input_tokens": 50,
                "cache_write_input_tokens": written,
                "output_tokens": 1,
            },
            model,
        )
        is None
    )


def test_reported_cache_writes_require_a_known_write_price():
    model = {"input_cost_per_million": 2, "output_cost_per_million": 10}

    assert (
        estimate_sample_cost(
            {"input_tokens": 100, "cache_write_input_tokens": 10, "output_tokens": 1},
            model,
        )
        is None
    )


def test_glm_5_3_uses_official_native_rates_and_cache_discount():
    model = apply_public_pricing({"provider": "zai", "model": "glm-5.3"})
    assert model["input_cost_per_million"] == 1.4
    assert model["output_cost_per_million"] == 4.4
    assert model["cached_input_cost_per_million"] == 0.26
    assert model["pricing_metadata"]["as_of"] == "2026-12-19"
    assert model["pricing_metadata"]["source_url"] == (
        "https://docs.z.ai/guides/overview/pricing"
    )
    assert estimate_sample_cost(
        {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 100},
        model,
    ) == pytest.approx(0.000928)


def test_glm_5_4_snapshot_prices_with_cached_input():
    model = apply_public_pricing({"provider": "zai", "model": "glm-5.4"})
    assert model["input_cost_per_million"] == 1.4
    assert model["output_cost_per_million"] == 4.4
    assert model["cached_input_cost_per_million"] == 0.26
    assert model["pricing_metadata"]["as_of"] == "2026-12-19"
    assert model["pricing_metadata"]["source_url"] == (
        "https://docs.z.ai/guides/overview/pricing"
    )


def test_gemini_3_8_flash_uses_the_current_introductory_rate(snapshot_review_day):
    model = apply_public_pricing({"provider": "gemini", "model": "gemini-3.8-flash"})

    assert model["input_cost_per_million"] == 0.75
    assert model["output_cost_per_million"] == 3.75
    assert model["cached_input_cost_per_million"] == 0.075
    assert model["pricing_metadata"]["as_of"] == "2026-12-22"
    assert model["pricing_metadata"]["source_url"] == (
        "https://aistudio.google.com/docs/pricing"
    )


def test_gemini_4_is_not_invented_as_a_public_snapshot():
    model = apply_public_pricing({"provider": "gemini", "model": "gemini-4"})

    assert "input_cost_per_million" not in model
    assert "pricing_metadata" not in model


@pytest.mark.parametrize(
    "model_id", ["deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"]
)
def test_deepseek_flash_snapshot_uses_conservative_peak_rates(model_id):
    model = apply_public_pricing({"provider": "deepseek", "model": model_id})

    assert model["input_cost_per_million"] == 0.3
    assert model["output_cost_per_million"] == 1.2
    assert model["cached_input_cost_per_million"] == 0.006
    assert model["pricing_metadata"]["as_of"] == "2026-12-23"
    assert model["pricing_metadata"]["source_url"] == (
        "https://api-docs.deepseek.com/quick_start/pricing"
    )


def test_qwen_4_max_official_snapshot_pricing():
    model = apply_public_pricing({"provider": "qwen", "model": "qwen4-max"})

    assert model["input_cost_per_million"] == 1.5
    assert model["output_cost_per_million"] == 4.5
    assert model["cached_input_cost_per_million"] is None
    assert model["cache_write_input_cost_per_million"] is None
    assert model["pricing_metadata"]["as_of"] == "2026-12-23"
    assert model["pricing_metadata"]["source_url"] == (
        "https://www.alibabacloud.com/help/en/model-studio/model-pricing"
    )
    written = {
        "input_tokens": 100,
        "cache_write_input_tokens": 50,
        "output_tokens": 10,
    }
    assert estimate_sample_cost(written, model) is None
    unwritten = {**written, "cache_write_input_tokens": 0}
    assert estimate_sample_cost(unwritten, model) == pytest.approx(0.000195)


def test_reapplied_snapshot_drops_a_cache_write_rate_the_bundle_removed():
    saved = {
        "provider": "qwen",
        "model": "qwen4-max",
        "input_cost_per_million": 1.5,
        "output_cost_per_million": 4.5,
        "cache_write_input_cost_per_million": 1.875,
        "pricing_metadata": {"source": "official snapshot", "as_of": "2026-12-15"},
    }

    applied = apply_public_pricing(saved)
    assert applied["cache_write_input_cost_per_million"] is None


def test_unknown_bundled_write_rate_keeps_the_plan_estimate():
    budget = estimate_budget(
        {
            "prompt": "a" * 4000,
            "models": [{"provider": "qwen", "model": "qwen4-max"}],
            "repetitions": 1,
            "warmups": 0,
            "request": {"max_output_tokens": 100},
        }
    )

    assert budget["estimated_cost_usd"] == pytest.approx((1000 * 1.5 + 100 * 4.5) / 1e6)


def test_qwen_3_8_max_official_snapshot_pricing():
    model = apply_public_pricing({"provider": "qwen", "model": "qwen3.8-max"})

    assert model["input_cost_per_million"] == 2.0
    assert model["output_cost_per_million"] == 6.0
    assert model["cached_input_cost_per_million"] is None
    assert model["pricing_metadata"]["as_of"] == "2026-12-23"
    assert model["pricing_metadata"]["source_url"] == (
        "https://www.alibabacloud.com/help/en/model-studio/model-pricing"
    )


def test_qwen_3_8_flash_official_snapshot_pricing():
    model = apply_public_pricing({"provider": "qwen", "model": "qwen3.8-flash"})

    assert model["input_cost_per_million"] == 0.15
    assert model["output_cost_per_million"] == 0.47
    assert model["cached_input_cost_per_million"] is None
    assert model["pricing_metadata"]["as_of"] == "2026-12-23"
    assert model["pricing_metadata"]["source_url"] == (
        "https://www.alibabacloud.com/help/en/model-studio/model-pricing"
    )


def test_qwen_3_7_plus_uses_list_rates_not_the_temporary_discount():
    from llm_preflight.pricing import estimate_sample_cost

    model = apply_public_pricing({"provider": "qwen", "model": "qwen3.7-plus"})

    assert model["input_cost_per_million"] == 0.4
    assert model["output_cost_per_million"] == 1.6
    assert model["cached_input_cost_per_million"] == 0.08
    assert model["pricing_tiers"][1] == {
        "input_cost_per_million": 1.2,
        "output_cost_per_million": 4.8,
        "cached_input_cost_per_million": 0.24,
    }
    assert model["pricing_metadata"]["as_of"] == "2026-12-23"
    assert (
        estimate_sample_cost({"input_tokens": 400_000, "output_tokens": 0}, model)
        == 0.48
    )
    assert model["pricing_metadata"]["source_url"] == (
        "https://www.alibabacloud.com/help/en/model-studio/model-pricing"
    )


def test_claude_opus_5_5_official_snapshot_pricing():
    model = apply_public_pricing({"provider": "anthropic", "model": "claude-opus-5-5"})

    assert model["input_cost_per_million"] == 4.0
    assert model["output_cost_per_million"] == 20.0
    assert model["cached_input_cost_per_million"] == 0.2
    assert model["pricing_metadata"]["as_of"] == "2026-12-22"
    assert model["pricing_metadata"]["source_url"] == (
        "https://platform.claude.com/docs/en/about-claude/pricing"
    )


def test_grok_4_7_uses_official_200k_breakpoint():
    model = apply_public_pricing({"provider": "xai", "model": "grok-4.7"})

    assert model["input_cost_per_million"] == 2.0
    assert model["output_cost_per_million"] == 6.0
    assert model["cached_input_cost_per_million"] == 0.5
    assert model["pricing_tiers"][1] == {
        "input_cost_per_million": 4.0,
        "output_cost_per_million": 12.0,
        "cached_input_cost_per_million": 1.0,
    }
    assert model["pricing_metadata"]["as_of"] == "2026-12-22"


def test_claude_fable_5_1_official_snapshot_pricing():
    model = apply_public_pricing({"provider": "anthropic", "model": "claude-fable-5-1"})

    assert model["input_cost_per_million"] == 10.0
    assert model["output_cost_per_million"] == 50.0
    assert model["cached_input_cost_per_million"] == 0.25
    assert model["pricing_metadata"]["as_of"] == "2026-12-22"


def test_claude_fable_5_2_official_snapshot_pricing():
    model = apply_public_pricing({"provider": "anthropic", "model": "claude-fable-5-2"})

    assert model["input_cost_per_million"] == 8.0
    assert model["output_cost_per_million"] == 40.0
    assert model["cached_input_cost_per_million"] == 0.2
    assert "cache_write_input_cost_per_million" not in model
    assert model["pricing_metadata"]["as_of"] == "2026-12-22"
    assert model["pricing_metadata"]["source_url"] == (
        "https://platform.claude.com/docs/en/about-claude/pricing"
    )
    sample = {
        "input_tokens": 1000,
        "cached_input_tokens": 100,
        "output_tokens": 10,
    }
    assert estimate_sample_cost(sample, model) == pytest.approx(0.00762)
    # Five-minute and one-hour writes are priced differently: unknown, not guessed.
    assert (
        estimate_sample_cost({**sample, "cache_write_input_tokens": 100}, model) is None
    )


def test_deepseek_v4_pro_snapshot_uses_conservative_peak_rates():
    model = apply_public_pricing({"provider": "deepseek", "model": "deepseek-v4-pro"})

    assert model["input_cost_per_million"] == 1.32
    assert model["output_cost_per_million"] == 3.96
    assert model["cached_input_cost_per_million"] == 0.044
    assert model["pricing_metadata"]["as_of"] == "2026-12-23"
    assert model["pricing_metadata"]["source_url"] == (
        "https://api-docs.deepseek.com/quick_start/pricing"
    )


@pytest.mark.parametrize("model_id", ["jev-latest", "jev-1.13.0"])
def test_jev_snapshot_prices_input_only(model_id):
    model = apply_public_pricing({"provider": "typesafe", "model": model_id})

    assert model["input_cost_per_million"] == 0.042
    assert model["output_cost_per_million"] == 0.0
    assert model["pricing_metadata"]["as_of"] == "2026-12-22"
    assert model["pricing_metadata"]["source_url"] == "https://docs.typesafe.ai/models"


@pytest.mark.parametrize(
    ("model_id", "input_price", "output_price"),
    [
        (m, i, o)
        for m, i, o in [
            ("command-r-plus-08-2024", 2.5, 10.0),
            ("command-r-03-2024", 0.5, 1.5),
            ("command-r", 0.5, 1.5),
            ("command-r-plus-04-2024", 3.0, 15.0),
            ("command-r-plus", 3.0, 15.0),
            ("command-light", 0.3, 0.6),
        ]
    ],
)
def test_cohere_snapshot_prices_come_from_the_pricing_faq(
    model_id, input_price, output_price
):
    model = apply_public_pricing({"provider": "cohere", "model": model_id})

    assert model["input_cost_per_million"] == input_price
    assert model["output_cost_per_million"] == output_price
    assert model["pricing_metadata"]["as_of"] == "2026-12-21"
    assert model["pricing_metadata"]["source_url"] == "https://cohere.com/pricing"


def test_public_pricing_snapshot_is_reviewed_for_this_release():
    from llm_preflight.pricing import PUBLIC_PRICING, PUBLIC_PRICING_SOURCES

    assert PUBLIC_PRICING == {
        ("zai", "glm-5.3-flash"): (0.15, 0.5, "2026-12-19"),
        ("zai", "glm-5.3-flashx"): (0.37, 1.25, "2026-12-19"),
        ("anthropic", "claude-mythos-5"): (10.0, 50.0, "2026-12-23"),
        ("qwen", "qwen4-35b-a3b"): (0.06, 0.36, "2026-12-23"),
        ("anthropic", "claude-mythos-5-1"): (10, 50, "2026-12-23"),
        ("moonshot", "kimi-k3.1-pro"): (2, 10, "2026-12-29"),
        ("moonshot", "kimi-k3.1-pro-highspeed"): (4, 20, "2026-12-29"),
        ("moonshot", "kimi-k3.2-flash"): (0.3, 1.2, "2026-12-29"),
        ("minimax", "MiniMax-M3.1-Flash"): (0.15, 0.6, "2026-12-23"),
        ("minimax", "MiniMax-M3"): (0.3, 1.2, "2026-12-23"),
        ("minimax", "MiniMax-M4"): (0.8, 3.1, "2026-12-23"),
        ("minimax", "MiniMax-M4-Highspeed"): (1.6, 6.2, "2026-12-23"),
        ("mistral", "mistral-large-4"): (0.7, 2.1, "2026-12-22"),
        ("mistral", "mistral-large-4-0"): (0.7, 2.1, "2026-12-22"),
        ("mistral", "mistral-small-4-0-26-03"): (0.15, 0.6, "2026-12-19"),
        ("mistral", "mistral-small-2603"): (0.15, 0.6, "2026-12-19"),
        ("mistral", "ministral-3-14b-25-12"): (0.2, 0.2, "2026-12-19"),
        ("mistral", "ministral-14b-2512"): (0.2, 0.2, "2026-12-19"),
        ("mistral", "ministral-3-8b-25-12"): (0.15, 0.15, "2026-12-19"),
        ("mistral", "ministral-8b-2512"): (0.15, 0.15, "2026-12-19"),
        ("mistral", "ministral-3-3b-25-12"): (0.1, 0.1, "2026-12-19"),
        ("mistral", "ministral-3b-2512"): (0.1, 0.1, "2026-12-19"),
        ("mistral", "mistral-5-flash"): (0.21, 0.6, "2026-12-18"),
        ("mistral", "mistral-5-0-flash"): (0.21, 0.6, "2026-12-18"),
        ("mistral", "mistral-5-nano"): (0.105, 0.3, "2026-12-18"),
        ("mistral", "mistral-5-0-nano"): (0.105, 0.3, "2026-12-18"),
        ("bedrock", "global.amazon.ergo-1.0"): (1.0, 3.0, "2026-12-19"),
        ("bedrock", "us.amazon.ergo-1.0"): (1.1, 3.3, "2026-12-19"),
        ("cohere", "command-r-plus-08-2024"): (2.5, 10.0, "2026-12-21"),
        ("cohere", "command-r-03-2024"): (0.5, 1.5, "2026-12-21"),
        ("cohere", "command-r"): (0.5, 1.5, "2026-12-21"),
        ("cohere", "command-r-plus-04-2024"): (3.0, 15.0, "2026-12-21"),
        ("cohere", "command-r-plus"): (3.0, 15.0, "2026-12-21"),
        ("cohere", "command-light"): (0.3, 0.6, "2026-12-21"),
        ("meta", "muse-wonder-1.0"): (4.0, 20.0, "2026-12-23"),
        ("meta", "muse-spark-1.3"): (1.25, 4.25, "2026-12-23"),
        ("meta", "muse-spark-1.2"): (1.25, 4.25, "2026-12-23"),
        ("meta", "muse-spark-1.1"): (1.25, 4.25, "2026-12-23"),
        ("meta", "muse-ember-1.0"): (0.1, 0.5, "2026-12-23"),
        ("meta", "muse-ember-1.1"): (0.07, 0.35, "2026-12-23"),
        ("openai", "gpt-5.6-luna"): (0.2, 1.2, "2026-12-22"),
        ("openai", "gpt-5.6-terra"): (2.0, 12.0, "2026-12-19"),
        ("openai", "gpt-5.6-sol"): (5.0, 30.0, "2026-12-19"),
        ("openai", "gpt-5.5"): (5.0, 30.0, "2026-12-22"),
        ("openai", "gpt-5.4-mini"): (0.75, 4.5, "2026-12-22"),
        ("openai", "gpt-5.4-nano"): (0.2, 1.25, "2026-12-22"),
        ("openai", "gpt-4.1"): (2.0, 8.0, "2026-12-22"),
        ("openai", "gpt-4.1-mini"): (0.4, 1.6, "2026-12-22"),
        ("openai", "gpt-4.1-nano"): (0.1, 0.4, "2026-12-22"),
        ("openai", "gpt-6-astra"): (10.0, 50.0, "2026-12-22"),
        ("openai", "gpt-6.1-sol"): (2.0, 10.0, "2026-12-22"),
        ("openai", "gpt-6.1-terra"): (1.0, 5.0, "2026-12-22"),
        ("openai", "gpt-6.2-astra"): (8.0, 40.0, "2026-12-22"),
        ("openai", "gpt-6.2-sol"): (2.0, 10.0, "2026-12-22"),
        ("openai", "gpt-6.3-astra"): (8.0, 40.0, "2026-12-23"),
        ("openai", "gpt-6-sol"): (2.0, 10.0, "2026-12-22"),
        ("openai", "gpt-6-luna"): (0.1, 0.5, "2026-12-22"),
        ("openai", "gpt-6-cyber"): (20.0, 100.0, "2026-12-21"),
        ("openai", "gpt-6.2-cyber"): (40.0, 200.0, "2026-12-22"),
        ("anthropic", "claude-opus-5-6"): (4.0, 20.0, "2026-12-22"),
        ("anthropic", "claude-sonnet-5-6"): (2.0, 10.0, "2026-12-22"),
        ("openai", "gpt-5.6-cyber"): (12.5, 75.0, "2026-12-22"),
        ("gemini", "gemini-3.1-flash-lite"): (0.25, 1.5, "2026-12-22"),
        ("gemini", "gemini-3.1-pro-preview"): (2.0, 12.0, "2026-12-22"),
        ("gemini", "gemini-3.6-flash"): (0.75, 3.75, "2026-12-22"),
        ("gemini", "gemini-3.8-flash"): (0.75, 3.75, "2026-12-22"),
        ("gemini", "gemini-4-argon"): (4.0, 20.0, "2026-12-22"),
        ("gemini", "gemini-4-carbon"): (4.0, 20.0, "2026-12-22"),
        ("gemini", "gemini-4-hydrogen"): (1.5, 7.5, "2026-12-22"),
        ("gemini", "gemini-4-neon"): (3.0, 15.0, "2026-12-22"),
        ("gemini", "gemini-helium"): (1.5, 7.5, "2026-12-19"),
        ("anthropic", "claude-sonnet-5"): (2.0, 10.0, "2026-12-22"),
        ("anthropic", "claude-sonnet-5-5"): (2.0, 10.0, "2026-12-23"),
        ("anthropic", "claude-haiku-5-5"): (0.1, 0.5, "2026-12-23"),
        ("anthropic", "claude-haiku-4-5-20251001"): (1.0, 5.0, "2026-12-23"),
        ("anthropic", "claude-fable-5"): (10.0, 50.0, "2026-12-22"),
        ("anthropic", "claude-fable-5-1"): (10.0, 50.0, "2026-12-22"),
        ("anthropic", "claude-fable-5-2"): (8.0, 40.0, "2026-12-22"),
        ("anthropic", "claude-mythos-5-2"): (8.0, 40.0, "2026-12-22"),
        ("anthropic", "claude-opus-4-8"): (5.0, 25.0, "2026-12-22"),
        ("anthropic", "claude-opus-4-5-20251101"): (5.0, 25.0, "2026-12-22"),
        ("anthropic", "claude-opus-4-6"): (5.0, 25.0, "2026-12-22"),
        ("anthropic", "claude-opus-4-7"): (5.0, 25.0, "2026-12-22"),
        ("anthropic", "claude-sonnet-4-6"): (3.0, 15.0, "2026-12-22"),
        ("anthropic", "claude-opus-5"): (5.0, 25.0, "2026-12-22"),
        ("anthropic", "claude-opus-5-5"): (4.0, 20.0, "2026-12-22"),
        ("xai", "grok-4.3"): (1.25, 2.5, "2026-12-22"),
        ("xai", "grok-4.20-0309-reasoning"): (1.25, 2.5, "2026-12-22"),
        ("xai", "grok-4.20-0309-non-reasoning"): (1.25, 2.5, "2026-12-22"),
        ("xai", "grok-4.20-multi-agent-0309"): (1.25, 2.5, "2026-12-22"),
        ("xai", "grok-4.5"): (2.0, 6.0, "2026-12-22"),
        ("xai", "grok-4.6"): (2.0, 6.0, "2026-12-22"),
        ("xai", "grok-4.7"): (2.0, 6.0, "2026-12-22"),
        ("deepseek", "deepseek-flash"): (0.3, 1.2, "2026-12-23"),
        ("deepseek", "deepseek-v4-flash"): (0.3, 1.2, "2026-12-23"),
        ("deepseek", "deepseek-v4-flash-vision-exp"): (0.3, 1.2, "2026-12-23"),
        ("deepseek", "deepseek-v4-pro"): (1.32, 3.96, "2026-12-23"),
        ("qwen", "qwen4-max"): (1.5, 4.5, "2026-12-23"),
        ("qwen", "qwen3.8-max"): (2.0, 6.0, "2026-12-23"),
        ("qwen", "qwen3.8-flash"): (0.15, 0.47, "2026-12-23"),
        ("qwen", "qwen3.7-plus"): (0.4, 1.6, "2026-12-23"),
        ("zai", "glm-5.4"): (1.4, 4.4, "2026-12-19"),
        ("zai", "glm-5.3"): (1.4, 4.4, "2026-12-19"),
        ("typesafe", "jev-latest"): (0.042, 0.0, "2026-12-22"),
        ("typesafe", "jev-1.13.0"): (0.042, 0.0, "2026-12-22"),
        ("typesafe", "jev-1.14.0"): (0.042, 0.0, "2026-12-22"),
    }
    assert set(PUBLIC_PRICING_SOURCES) == set(PUBLIC_PRICING)
    assert all(
        source.startswith("https://") for source in PUBLIC_PRICING_SOURCES.values()
    )
    assert PUBLIC_PRICING_SOURCES[("xai", "grok-4.3")] == (
        "https://docs.x.ai/developers/pricing"
    )
    assert PUBLIC_PRICING_SOURCES[("openai", "gpt-5.6-luna")] == (
        "https://developers.openai.com/api/docs/models/gpt-5.6-luna"
    )


def test_approved_smoke_cohort_has_complete_current_pricing(snapshot_review_day):
    approved = json.loads(Path("examples/approved-smoke.json").read_text())

    report = pricing_coverage_report(
        resolve_pricing(approved["models"])["models"],
        today=date(2026, 12, 22),
        require_current_pricing=True,
    )

    assert report["summary"] == {
        "selected": 6,
        "billable": 6,
        "exempt": 0,
        "priced": 6,
        "undated": 0,
        "stale": 0,
        "unknown": 0,
    }
    assert report["enforcement_ok"] is True


def test_gpt_5_6_sol_bundles_post_promotion_rates():
    model = apply_public_pricing({"provider": "openai", "model": "gpt-5.6-sol"})
    assert model["input_cost_per_million"] == 5.0
    assert model["output_cost_per_million"] == 30.0
    assert model["cached_input_cost_per_million"] == 0.5
    assert model["cache_write_input_cost_per_million"] == 6.25
    short, long = model["pricing_tiers"]
    assert short == {
        "up_to_input_tokens": 272_000,
        "input_cost_per_million": 5.0,
        "output_cost_per_million": 30.0,
        "cached_input_cost_per_million": 0.5,
        "cache_write_input_cost_per_million": 6.25,
    }
    assert long == {
        "input_cost_per_million": 10.0,
        "output_cost_per_million": 45.0,
        "cached_input_cost_per_million": 1.0,
        "cache_write_input_cost_per_million": 12.5,
    }
    assert model["pricing_metadata"]["as_of"] == "2026-12-19"
    assert model["pricing_metadata"]["source_url"] == (
        "https://developers.openai.com/api/docs/models/gpt-5.6-sol"
    )


def test_gpt_5_6_terra_rates_confirmed_and_redated():
    model = apply_public_pricing({"provider": "openai", "model": "gpt-5.6-terra"})
    assert model["input_cost_per_million"] == 2.0
    assert model["output_cost_per_million"] == 12.0
    assert model["pricing_metadata"]["as_of"] == "2026-12-19"


def test_gpt_5_6_sol_review_date_goes_stale_after_30_days():
    models = resolve_pricing([{"provider": "openai", "model": "gpt-5.6-sol"}])["models"]
    assert models[0]["pricing_metadata"]["as_of"] == "2026-12-19"

    last_fresh = pricing_coverage_report(
        models, today=date(2027, 1, 18), require_current_pricing=True
    )
    assert last_fresh["summary"]["priced"] == 1
    assert last_fresh["enforcement_ok"] is True

    expired = pricing_coverage_report(
        models, today=date(2027, 1, 19), require_current_pricing=True
    )
    assert expired["summary"]["stale"] == 1
    assert expired["models"][0]["status"] == "stale"
    assert expired["enforcement_ok"] is False


def test_mock_fixtures_do_not_count_as_priced_billable_models():
    report = pricing_coverage_report(
        [
            {"provider": "mock", "model": "local", "response": "ok"},
            {
                "provider": "openai",
                "model": "priced",
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {
                    "source": "official snapshot",
                    "as_of": "2026-08-11",
                },
            },
        ],
        today=date(2026, 8, 11),
    )

    assert report["summary"] == {
        "selected": 2,
        "billable": 1,
        "exempt": 1,
        "priced": 1,
        "undated": 0,
        "stale": 0,
        "unknown": 0,
    }


def test_pricing_freshness_report_flags_stale_public_registry_entries():
    report = pricing_freshness_report(
        [
            {
                "provider": "openai",
                "model": "gpt-4.1",
                "input_cost_per_million": 2,
                "output_cost_per_million": 8,
                "pricing_metadata": {
                    "source": "official snapshot",
                    "as_of": "2026-01-01",
                },
            }
        ],
        today=date(2026, 7, 13),
        max_age_days=30,
    )

    assert report["ok"] is False
    assert report["warnings"] == [
        {
            "model": "gpt-4.1",
            "provider": "openai",
            "severity": "warning",
            "code": "stale_pricing",
            "message": "official pricing snapshot is stale by 193 days",
            "source": "official snapshot",
            "as_of": "2026-01-01",
        }
    ]


def test_pricing_freshness_report_flags_unknown_prices():
    report = pricing_freshness_report(
        [{"provider": "openai_compatible", "model": "local"}],
        today=date(2026, 7, 13),
    )

    assert report["ok"] is False
    assert report["warnings"][0]["message"] == "pricing is unknown"


def test_pricing_freshness_report_flags_stale_openrouter_catalog_entries():
    report = pricing_freshness_report(
        [
            {
                "provider": "openrouter",
                "model": "vendor/model",
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {
                    "source": "openrouter routed",
                    "as_of": "2026-01-01",
                },
            }
        ],
        today=date(2026, 8, 11),
    )

    assert (
        report["warnings"][0]["message"]
        == "openrouter routed pricing is stale by 222 days"
    )


def test_pricing_freshness_report_rejects_an_undated_price_override():
    report = pricing_freshness_report(
        [
            {
                "provider": "openai",
                "model": "custom",
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {"source": "user override"},
            }
        ]
    )

    assert report["warnings"][0]["message"] == "pricing source has no as-of date"


def test_pricing_freshness_report_rejects_an_invalid_as_of_date():
    report = pricing_freshness_report(
        [
            {
                "provider": "openai",
                "model": "custom",
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {
                    "source": "official snapshot",
                    "as_of": "not-a-date",
                },
            }
        ]
    )

    assert (
        report["warnings"][0]["message"] == "pricing source has an invalid as-of date"
    )


def test_pricing_coverage_reports_selected_models_and_actionable_remediation():
    report = pricing_coverage_report(
        [
            {
                "provider": "openrouter",
                "model": "vendor/model",
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {
                    "source": "live catalog",
                    "as_of": "2026-08-11",
                    "prompt_sizes": "all",
                },
            },
            {"provider": "gemini", "model": "new-model"},
            {
                "provider": "openai",
                "model": "old-model",
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {
                    "source": "official snapshot",
                    "as_of": "2026-01-01",
                },
            },
        ],
        today=date(2026, 8, 11),
    )

    assert report["ok"] is False
    assert report["summary"] == {
        "selected": 3,
        "billable": 3,
        "exempt": 0,
        "priced": 1,
        "undated": 0,
        "stale": 1,
        "unknown": 1,
    }
    assert report["models"] == [
        {
            "provider": "gemini",
            "model": "new-model",
            "name": "new-model",
            "status": "unknown",
            "source": "unknown",
            "source_url": None,
            "as_of": None,
            "remediation": "add a reviewed direct-provider price override or update the official snapshot",
        },
        {
            "provider": "openai",
            "model": "old-model",
            "name": "old-model",
            "status": "stale",
            "source": "official snapshot",
            "source_url": None,
            "as_of": "2026-01-01",
            "remediation": "upgrade llm-preflight for a refreshed official snapshot or add a reviewed price override",
        },
        {
            "provider": "openrouter",
            "model": "vendor/model",
            "name": "vendor/model",
            "status": "priced",
            "source": "live catalog",
            "source_url": None,
            "as_of": "2026-08-11",
            "remediation": None,
        },
    ]


def test_pricing_coverage_reports_undated_prices_without_calling_them_stale():
    report = pricing_coverage_report(
        [
            {
                "provider": "openai",
                "model": "custom",
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {"source": "user override"},
            }
        ]
    )

    assert report["ok"] is True
    assert report["enforcement_ok"] is True
    assert report["summary"] == {
        "selected": 1,
        "billable": 1,
        "exempt": 0,
        "priced": 0,
        "undated": 1,
        "stale": 0,
        "unknown": 0,
    }
    assert report["models"][0]["status"] == "undated"
    assert report["models"][0]["remediation"] == (
        "add a reviewed ISO-8601 as-of date to the pricing metadata"
    )


def test_pricing_coverage_keeps_duplicate_model_rows_independent():
    report = pricing_coverage_report(
        [
            {
                "provider": "openai_compatible",
                "model": "same-id",
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {
                    "source": "user override",
                    "as_of": "2026-08-01",
                },
            },
            {"provider": "openai_compatible", "model": "same-id"},
        ],
        today=date(2026, 8, 11),
    )

    assert [entry["status"] for entry in report["models"]] == ["priced", "unknown"]
    assert report["summary"] == {
        "selected": 2,
        "billable": 2,
        "exempt": 0,
        "priced": 1,
        "undated": 0,
        "stale": 0,
        "unknown": 1,
    }


def test_pricing_coverage_marks_an_invalid_as_of_date_undated_with_a_specific_remedy():
    report = pricing_coverage_report(
        [
            {
                "provider": "openai",
                "model": "custom",
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {
                    "source": "user override",
                    "as_of": "not-a-date",
                },
            }
        ]
    )

    assert report["models"][0]["status"] == "undated"
    assert report["warnings"][0]["code"] == "invalid_as_of"
    assert report["models"][0]["remediation"] == (
        "replace the pricing metadata as-of date with a valid ISO-8601 date"
    )


def test_current_pricing_enforcement_expires_old_user_overrides():
    models = [
        {
            "provider": "openai",
            "model": "custom",
            "input_cost_per_million": 1,
            "output_cost_per_million": 2,
            "pricing_metadata": {
                "source": "user override",
                "as_of": "2020-01-01",
            },
        }
    ]

    assert (
        pricing_coverage_report(models, today=date(2026, 8, 11))["models"][0]["status"]
        == "priced"
    )
    enforced = pricing_coverage_report(
        models, today=date(2026, 8, 11), require_current_pricing=True
    )
    assert enforced["models"][0]["status"] == "stale"
    assert enforced["enforcement_ok"] is False


@pytest.mark.parametrize(
    "source",
    ["user override", "official provider pricing", "custom", "unknown", "live catalog"],
)
@pytest.mark.parametrize("provider", ["openai", "openrouter"])
@pytest.mark.parametrize(
    ("as_of", "status", "enforced"),
    [
        ("2026-08-11", "priced", True),
        ("2026-07-12", "priced", True),
        ("2026-07-11", "stale", False),
        (None, "undated", False),
        ("invalid", "undated", False),
        ("2026-08-12", "undated", False),
    ],
)
def test_strict_pricing_dates_apply_to_all_source_labels(
    source, provider, as_of, status, enforced
):
    model = {
        "provider": provider,
        "model": "test-model",
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
        "pricing_metadata": {"source": source, "as_of": as_of},
    }
    result = pricing_coverage_report(
        [model], today=date(2026, 8, 11), require_current_pricing=True
    )
    assert result["models"][0]["status"] == status
    assert result["enforcement_ok"] is enforced
    freshness = pricing_freshness_report(
        [model], today=date(2026, 8, 11), enforce_override_freshness=True
    )
    assert freshness["warnings"] == result["warnings"]
    if as_of == "2026-08-12":
        assert result["warnings"][0]["code"] == "future_as_of"


def test_default_custom_override_policy_and_strict_mock_exemption_are_preserved():
    models = [
        {
            "provider": "openai",
            "model": "test-model",
            "input_cost_per_million": 1,
            "output_cost_per_million": 2,
            "pricing_metadata": {
                "source": "official provider pricing",
                "as_of": "2020-01-01",
            },
        },
        {"provider": "mock", "model": "test-model"},
    ]
    assert (
        pricing_coverage_report(models, today=date(2026, 8, 11))["enforcement_ok"]
        is True
    )
    result = pricing_coverage_report(
        models, today=date(2026, 8, 11), require_current_pricing=True
    )
    assert result["enforcement_ok"] is False
    assert result["summary"]["exempt"] == 1


def test_public_snapshot_metadata_is_refreshed_after_a_package_upgrade(monkeypatch):
    from llm_preflight import pricing

    model = {
        "provider": "openai",
        "model": "gpt-4.1",
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
        "pricing_metadata": {
            "source": "official snapshot",
            "as_of": "2026-01-01",
        },
    }
    monkeypatch.setitem(
        pricing.PUBLIC_PRICING,
        ("openai", "gpt-4.1"),
        (3, 4, "2026-08-11"),
    )

    refreshed = apply_public_pricing(model)

    assert refreshed["input_cost_per_million"] == 3
    assert refreshed["output_cost_per_million"] == 4
    assert refreshed["pricing_metadata"]["as_of"] == "2026-08-11"


def test_claude_mythos_5_uses_its_overview_rates():
    model = apply_public_pricing({"provider": "anthropic", "model": "claude-mythos-5"})

    assert model["input_cost_per_million"] == 10.0
    assert model["output_cost_per_million"] == 50.0
    assert model["cached_input_cost_per_million"] == 1.0
    assert model["pricing_metadata"]["as_of"] == "2026-12-23"
    assert model["pricing_metadata"]["source_url"] == (
        "https://platform.claude.com/docs/en/models/mythos-5/overview"
    )
    written = {"input_tokens": 100, "cache_write_input_tokens": 50, "output_tokens": 1}
    assert estimate_sample_cost(written, model) is None


def test_qwen4_35b_a3b_uses_international_list_rate():
    model = apply_public_pricing({"provider": "qwen", "model": "qwen4-35b-a3b"})

    assert model["input_cost_per_million"] == 0.06
    assert model["output_cost_per_million"] == 0.36
    assert model["cached_input_cost_per_million"] is None
    assert "cache_write_input_cost_per_million" not in model
    assert model["pricing_metadata"]["as_of"] == "2026-12-23"
    assert model["pricing_metadata"]["source_url"] == (
        "https://www.alibabacloud.com/help/en/model-studio/model-pricing"
    )
    cached = {"input_tokens": 100, "cached_input_tokens": 50, "output_tokens": 10}
    assert estimate_sample_cost(cached, model) is None
    assert estimate_sample_cost(
        {**cached, "cached_input_tokens": 0}, model
    ) == pytest.approx((100 * 0.06 + 10 * 0.36) / 1e6)


@pytest.mark.parametrize("model_id", ["qwen4-max", "qwen3.8-max", "qwen3.8-flash"])
def test_native_model_studio_cache_price_needs_reviewed_account_evidence(model_id):
    model = apply_public_pricing({"provider": "qwen", "model": model_id})
    assert model["cached_input_cost_per_million"] is None
    assert model["pricing_metadata"]["source_url"] == (
        "https://www.alibabacloud.com/help/en/model-studio/model-pricing"
    )
    assert model["pricing_metadata"]["as_of"] == "2026-12-23"
    cached = {"input_tokens": 100, "cached_input_tokens": 50, "output_tokens": 10}
    assert estimate_sample_cost(cached, model) is None
    uncached = {**cached, "cached_input_tokens": 0}
    assert estimate_sample_cost(uncached, model) is not None
    reviewed = {
        **model,
        "cached_input_cost_per_million": 0.25,
        "pricing_metadata": {"source": "user override", "as_of": "2026-10-15"},
    }
    resolved = apply_public_pricing(reviewed)
    assert resolved["cached_input_cost_per_million"] == 0.25
    assert estimate_sample_cost(cached, resolved) is not None


@pytest.mark.parametrize(
    "total_input,multiplier,output_rate", [(272000, 1, 5), (272001, 2, 7.5)]
)
def test_terra_published_pricing_reaches_estimates_budget_and_freshness(
    total_input, multiplier, output_rate
):
    from llm_preflight.plan import estimate_budget

    model = apply_public_pricing({"provider": "openai", "model": "gpt-6.1-terra"})
    assert model["input_cost_per_million"] == 1
    assert model["output_cost_per_million"] == 5
    assert model["cached_input_cost_per_million"] == 0.05
    assert model["cache_write_input_cost_per_million"] == 1.25
    assert model["pricing_metadata"]["as_of"] == "2026-12-22"
    assert (
        model["pricing_metadata"]["source_url"]
        == "https://developers.openai.com/api/docs/models/gpt-6.1-terra"
    )
    sample = {
        "input_tokens": total_input,
        "cached_input_tokens": 10000,
        "cache_write_input_tokens": 1000,
        "output_tokens": 100,
    }
    assert estimate_sample_cost(sample, model) == pytest.approx(
        (
            (total_input - 11000) * multiplier
            + 10000 * 0.05 * multiplier
            + 1000 * 1.25 * multiplier
            + 100 * output_rate
        )
        / 1_000_000
    )
    budget = estimate_budget(
        {
            "prompt": "a" * (total_input - 32),
            "repetitions": 1,
            "warmups": 0,
            "request": {"max_output_tokens": 100, "retry": {"max_attempts": 1}},
        },
        [model],
    )
    assert budget["maximum_estimated_cost_usd"] == pytest.approx(
        (total_input * 1.25 * multiplier + 100 * output_rate) / 1_000_000
    )
    current = pricing_coverage_report(
        [model], today=date(2027, 1, 21), require_current_pricing=True
    )
    expired = pricing_coverage_report(
        [model], today=date(2027, 1, 22), require_current_pricing=True
    )
    assert current["enforcement_ok"] is True
    assert expired["enforcement_ok"] is False
    assert expired["models"][0]["status"] == "stale"


def test_cohere_command_a_plus_has_no_bundled_price():
    assert ("cohere", "command-a-plus-05-2026") not in PUBLIC_PRICING
    config = {"provider": "cohere", "model": "command-a-plus-05-2026"}
    model = apply_public_pricing(config)
    assert "input_cost_per_million" not in model
    report = pricing_coverage_report([model], today=date(2026, 11, 4))
    assert report["models"][0]["status"] == "unknown"
    assert (
        pricing_coverage_report(
            [model], today=date(2026, 11, 4), require_current_pricing=True
        )["enforcement_ok"]
        is False
    )
    assert (
        estimate_sample_cost({"input_tokens": 1000, "output_tokens": 100}, model)
        is None
    )


PUBLISHED_CACHE_READ_ROWS = [
    ("openai", "gpt-4.1", 2.0, 0.5),
    ("openai", "gpt-4.1-mini", 0.4, 0.1),
    ("openai", "gpt-5.4-mini", 0.75, 0.075),
    ("openai", "gpt-5.4-nano", 0.2, 0.02),
    ("anthropic", "claude-fable-5", 10.0, 1.0),
    ("anthropic", "claude-opus-5", 5.0, 0.5),
    ("anthropic", "claude-sonnet-5", 2.0, 0.2),
]


@pytest.mark.parametrize(
    ("provider", "model_id", "input_price", "cached_price"),
    PUBLISHED_CACHE_READ_ROWS,
)
def test_published_cache_read_rates_price_cache_hits(
    provider, model_id, input_price, cached_price
):
    model = apply_public_pricing({"provider": provider, "model": model_id})

    assert model["input_cost_per_million"] == input_price
    assert model["cached_input_cost_per_million"] == cached_price
    assert "cache_write_input_cost_per_million" not in model
    assert model["pricing_metadata"]["as_of"] == "2026-12-22"
    assert estimate_sample_cost(
        {"input_tokens": 1_000_000, "cached_input_tokens": 800_000, "output_tokens": 0},
        model,
    ) == pytest.approx(0.2 * input_price + 0.8 * cached_price)
    assert estimate_sample_cost(
        {"input_tokens": 1_000_000, "cached_input_tokens": 0, "output_tokens": 0},
        model,
    ) == pytest.approx(input_price)


def test_claude_5_cache_reads_take_us_inference_multiplier():
    usage = {
        "input_tokens": 1_000_000,
        "cached_input_tokens": 800_000,
        "output_tokens": 0,
    }
    model = apply_public_pricing({"provider": "anthropic", "model": "claude-opus-5"})

    assert estimate_sample_cost({**usage, "inference_geo": "us"}, model) == (
        pytest.approx(1.1 * estimate_sample_cost(usage, model))
    )


CLAUDE_4_X_ROWS = [
    ("claude-opus-4-5-20251101", 5.0, 25.0, 0.5),
    ("claude-opus-4-6", 5.0, 25.0, 0.5),
    ("claude-opus-4-7", 5.0, 25.0, 0.5),
    ("claude-sonnet-4-6", 3.0, 15.0, 0.3),
]


CACHE_READ_FIX_ROWS = [
    (
        "claude-haiku-4-5-20251001",
        1.0,
        0.1,
        "https://platform.claude.com/docs/en/models/haiku-4-5/overview",
    ),
    (
        "claude-opus-4-8",
        5.0,
        0.5,
        "https://platform.claude.com/docs/en/about-claude/pricing",
    ),
]


@pytest.mark.parametrize(
    "model_id",
    [
        "claude-sonnet-5",
        *[r[0] for r in CLAUDE_4_X_ROWS],
        *[r[0] for r in CACHE_READ_FIX_ROWS],
    ],
)
def test_cache_writes_stay_unpriced_for_new_cache_read_rows(model_id):
    model = apply_public_pricing({"provider": "anthropic", "model": model_id})

    assert (
        estimate_sample_cost(
            {"input_tokens": 100, "cache_write_input_tokens": 10, "output_tokens": 1},
            model,
        )
        is None
    )


@pytest.mark.parametrize(("model_id", "inp", "cached", "url"), CACHE_READ_FIX_ROWS)
def test_haiku_4_5_and_opus_4_8_price_cache_reads(model_id, inp, cached, url):
    model = apply_public_pricing({"provider": "anthropic", "model": model_id})

    assert model["cached_input_cost_per_million"] == cached
    expected_as_of = (
        "2026-12-23" if model_id == "claude-haiku-4-5-20251001" else "2026-12-22"
    )
    assert model["pricing_metadata"]["as_of"] == expected_as_of
    assert model["pricing_metadata"]["source_url"] == url
    assert "cache_write_input_cost_per_million" not in model
    assert estimate_sample_cost(
        {"input_tokens": 1_000_000, "cached_input_tokens": 800_000, "output_tokens": 0},
        model,
    ) == pytest.approx(0.2 * inp + 0.8 * cached)


def test_opus_4_8_cache_reads_take_us_inference_multiplier():
    usage = {
        "input_tokens": 1_000_000,
        "cached_input_tokens": 800_000,
        "output_tokens": 0,
    }
    model = apply_public_pricing({"provider": "anthropic", "model": "claude-opus-4-8"})

    assert estimate_sample_cost({**usage, "inference_geo": "us"}, model) == (
        pytest.approx(1.1 * estimate_sample_cost(usage, model))
    )


@pytest.mark.parametrize(("model_id", "inp", "cached", "url"), CACHE_READ_FIX_ROWS)
def test_owner_cached_only_price_on_claude_4_5_and_4_8_warns(
    model_id, inp, cached, url
):
    from llm_preflight.catalog import resolve_models

    models = [
        {
            "provider": "anthropic",
            "model": model_id,
            "cached_input_cost_per_million": 0.9,
        }
    ]
    warnings = _owner_warnings(models)

    assert [w["code"] for w in warnings] == ["owner_price_ignored"]
    assert f"ignored (applied {cached})" in warnings[0]["message"]
    resolved = resolve_models({"models": models})[0]
    assert resolved["cached_input_cost_per_million"] == cached


@pytest.mark.parametrize(("model_id", "inp", "out", "cached"), CLAUDE_4_X_ROWS)
def test_claude_4_x_official_snapshot_pricing(model_id, inp, out, cached):
    model = apply_public_pricing({"provider": "anthropic", "model": model_id})

    assert model["input_cost_per_million"] == inp
    assert model["output_cost_per_million"] == out
    assert model["cached_input_cost_per_million"] == cached
    assert model["pricing_metadata"]["as_of"] == "2026-12-22"
    assert model["pricing_metadata"]["source_url"] == (
        "https://platform.claude.com/docs/en/about-claude/pricing"
    )
    assert "cache_write_input_cost_per_million" not in model
    assert "pricing_tiers" not in model
    assert estimate_sample_cost(
        {"input_tokens": 900_000, "output_tokens": 0}, model
    ) == pytest.approx(0.9 * inp)


@pytest.mark.parametrize(("model_id", "inp", "out", "cached"), CLAUDE_4_X_ROWS)
def test_anthropic_4_x_rows_report_a_dry_run_cost(model_id, inp, out, cached):
    def budget_for(model):
        return estimate_budget(
            {"prompt": "hello", "models": [model], "repetitions": 1, "warmups": 0}
        )

    budget = budget_for({"provider": "anthropic", "model": model_id})
    at_these_rates = budget_for(
        {
            # The same provider, so the maximum gets the same input allowance.
            "provider": "anthropic",
            "model": "priced-by-the-owner",
            "input_cost_per_million": inp,
            "output_cost_per_million": out,
        }
    )

    for key in ("estimated_cost_usd", "maximum_estimated_cost_usd"):
        assert budget[key] is not None
        assert budget[key] == pytest.approx(at_these_rates[key])


def test_cached_plus_written_tokens_above_input_stay_unpriced():
    model = apply_public_pricing({"provider": "openai", "model": "gpt-4.1"})

    sample = {
        "input_tokens": 100,
        "cached_input_tokens": 80,
        "cache_write_input_tokens": 30,
        "output_tokens": 1,
    }

    assert estimate_sample_cost(sample, model) is None
    assert sample_cost_evidence(sample, model)[1] is True


def _owner_warnings(models):
    from llm_preflight.catalog import resolve_models
    from llm_preflight.pricing import owner_price_warnings

    return owner_price_warnings(models, resolve_models({"models": models}))


def test_owner_cached_only_price_on_snapshot_model_warns():
    from llm_preflight.catalog import resolve_models

    models = [
        {"provider": "openai", "model": "gpt-4.1", "cached_input_cost_per_million": 0.9}
    ]
    warnings = _owner_warnings(models)

    assert len(warnings) == 1
    assert warnings[0]["code"] == "owner_price_ignored"
    assert warnings[0]["severity"] == "warning"
    assert (
        "cached_input_cost_per_million 0.9 ignored (applied 0.5)"
        in (warnings[0]["message"])
    )
    assert resolve_models({"models": models})[0]["cached_input_cost_per_million"] == 0.5


def test_owner_input_only_price_on_snapshot_model_warns():
    warnings = _owner_warnings(
        [{"provider": "openai", "model": "gpt-4.1", "input_cost_per_million": 1.0}]
    )
    assert len(warnings) == 1
    assert "input_cost_per_million 1.0 ignored (applied 2.0)" in warnings[0]["message"]


@pytest.mark.parametrize(
    "model",
    [
        {
            "provider": "openai",
            "model": "gpt-4.1",
            "input_cost_per_million": 1.0,
            "output_cost_per_million": 2.0,
            "cached_input_cost_per_million": 0.9,
        },
        {
            "provider": "openai",
            "model": "gpt-4.1",
            "cached_input_cost_per_million": 0.5,
        },
        {
            "provider": "typesafe",
            "model": "jev-latest",
            "cached_input_cost_per_million": 9,
        },
        {
            "provider": "openai",
            "model": "not-a-model",
            "cached_input_cost_per_million": 1,
        },
        {
            "provider": "openai",
            "model": "gpt-4.1",
            "base_url": "https://proxy.example/v1",
            "cached_input_cost_per_million": 0.9,
        },
    ],
)
def test_owner_price_that_applies_or_is_not_snapshot_priced_does_not_warn(model):
    assert _owner_warnings([model]) == []


def test_owner_price_warning_judges_only_the_first_duplicate_row():
    first = {"provider": "openai", "model": "gpt-4.1"}
    second = {**first, "cached_input_cost_per_million": 0.9}
    from llm_preflight.catalog import resolve_models
    from llm_preflight.pricing import owner_price_warnings

    resolved = resolve_models({"models": [first]})
    assert owner_price_warnings([first, second], resolved) == []


def test_owner_price_warning_ignores_discovery_only_models():
    from llm_preflight.pricing import owner_price_warnings

    resolved = [{"provider": "openai", "model": "gpt-4.1"}]
    assert owner_price_warnings([], resolved) == []


_OWNER_TIERS = [
    {
        "input_cost_per_million": 9.0,
        "output_cost_per_million": 90.0,
        "cached_input_cost_per_million": 0.9,
    }
]


@pytest.mark.parametrize("model", ["gpt-5.5", "gpt-4.1"])
@pytest.mark.parametrize(
    "extra",
    [{}, {"cached_input_cost_per_million": 0.9}],
    ids=["tiers-only", "tiers-and-cached"],
)
def test_owner_tiers_replaced_by_snapshot_tiers_warn(model, extra):
    warnings = _owner_warnings(
        [
            {
                "provider": "openai",
                "model": model,
                "pricing_tiers": _OWNER_TIERS,
                **extra,
            }
        ]
    )
    assert len(warnings) == 1
    assert "owner pricing_tiers ignored" in warnings[0]["message"]


def test_owner_tiers_on_untiered_snapshot_row_are_dropped():
    from llm_preflight.pricing import estimate_sample_cost, resolve_pricing

    zero_tier = [{"input_cost_per_million": 0.0, "output_cost_per_million": 0.0}]
    model = {"provider": "openai", "model": "gpt-4.1", "pricing_tiers": zero_tier}
    resolved = resolve_pricing([model])["models"][0]

    assert "pricing_tiers" not in resolved
    assert resolved["pricing_metadata"]["source"] == "official snapshot"
    sample = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    assert estimate_sample_cost(sample, resolved) == 10.0


def test_persisted_snapshot_tiers_dropped_where_bundled_row_has_none():
    from llm_preflight.catalog import resolve_models

    resolved = resolve_models({"models": [{"provider": "openai", "model": "gpt-4.1"}]})[
        0
    ]
    persisted = {**resolved, "pricing_tiers": _OWNER_TIERS}

    again = resolve_models({"models": [persisted]})[0]

    assert "pricing_tiers" not in again
    assert _owner_warnings([persisted]) == []


def test_owner_price_with_tiers_on_untiered_snapshot_row_is_kept():
    from llm_preflight.catalog import resolve_models

    model = {
        "provider": "openai",
        "model": "gpt-4.1",
        "input_cost_per_million": 1.0,
        "output_cost_per_million": 2.0,
        "pricing_tiers": _OWNER_TIERS,
    }
    assert resolve_models({"models": [model]})[0]["pricing_tiers"] == _OWNER_TIERS
    assert _owner_warnings([model]) == []


def test_owner_cached_only_warning_leaves_the_pricing_fingerprint_unchanged():
    from llm_preflight.catalog import resolve_models
    from llm_preflight.plan import estimate_budget

    def fingerprint(model):
        config = {"prompt": "hi", "models": [model]}
        return estimate_budget(config)["pricing_fingerprint"]

    base = {"provider": "openai", "model": "gpt-4.1"}
    assert fingerprint({**base, "cached_input_cost_per_million": 0.9}) == fingerprint(
        base
    )
    assert resolve_models({"models": [base]})[0]["cached_input_cost_per_million"] == 0.5


def test_persisted_official_snapshot_row_does_not_warn():
    from llm_preflight.catalog import resolve_models

    resolved = resolve_models({"models": [{"provider": "openai", "model": "gpt-4.1"}]})[
        0
    ]
    assert _owner_warnings([resolved]) == []


def test_deepseek_restamp_changes_the_pricing_fingerprint_a_receipt_binds(monkeypatch):
    from datetime import datetime, timezone

    from llm_preflight import pricing
    from llm_preflight.approval import create_approval_receipt, verify_approval_receipt

    models = [{"provider": "deepseek", "model": "deepseek-flash"}]
    now = datetime(2026, 11, 17, tzinfo=timezone.utc)
    key = ("deepseek", "deepseek-flash")
    with monkeypatch.context() as old_snapshot:
        old_snapshot.setitem(
            pricing.PUBLIC_PRICING,
            key,
            (*pricing.PUBLIC_PRICING[key][:2], "2026-11-04"),
        )
        before = pricing.resolve_pricing(models)["fingerprint"]
    receipt = create_approval_receipt(
        {"pricing_fingerprint": before},
        note="reviewed",
        expires_at="2026-12-01T00:00:00+00:00",
        now=now,
    )
    plan = {"pricing_fingerprint": pricing.resolve_pricing(models)["fingerprint"]}

    verdict = verify_approval_receipt(receipt, plan, now=now)

    assert verdict["state"] == "mismatch"


def test_snapshot_review_day_covers_every_bundled_review_date(snapshot_review_day):
    from datetime import timedelta

    from llm_preflight.pricing import PUBLIC_PRICING

    dates = [date.fromisoformat(row[2]) for row in PUBLIC_PRICING.values()]
    message = "bump SNAPSHOT_REVIEW_DAY in tests/conftest.py"

    assert max(dates) <= snapshot_review_day, message
    assert snapshot_review_day <= min(dates) + timedelta(days=30), message


def test_top_level_cache_rates_match_the_first_pricing_tier():
    from llm_preflight.pricing import PUBLIC_PRICING_DETAILS

    checked = 0
    for key, detail in PUBLIC_PRICING_DETAILS.items():
        tiers = detail.get("pricing_tiers")
        if not tiers:
            continue
        for field in (
            "cached_input_cost_per_million",
            "cache_write_input_cost_per_million",
        ):
            assert detail.get(field) == tiers[0].get(field), (key, field)
        checked += 1
    assert checked


@pytest.mark.parametrize(
    "model_id,page,input_rate,output_rate",
    [
        ("mistral-small-4-0-26-03", "mistral-small-4-0-26-03", 0.15, 0.6),
        ("mistral-small-2603", "mistral-small-4-0-26-03", 0.15, 0.6),
        ("ministral-3-14b-25-12", "ministral-3-14b-25-12", 0.2, 0.2),
        ("ministral-14b-2512", "ministral-3-14b-25-12", 0.2, 0.2),
        ("ministral-3-8b-25-12", "ministral-3-8b-25-12", 0.15, 0.15),
        ("ministral-8b-2512", "ministral-3-8b-25-12", 0.15, 0.15),
        ("ministral-3-3b-25-12", "ministral-3-3b-25-12", 0.1, 0.1),
        ("ministral-3b-2512", "ministral-3-3b-25-12", 0.1, 0.1),
    ],
)
def test_mistral_price_rows_carry_their_printed_source(
    model_id, page, input_rate, output_rate
):
    model = apply_public_pricing({"provider": "mistral", "model": model_id})

    assert model["input_cost_per_million"] == input_rate
    assert model["output_cost_per_million"] == output_rate
    assert "cached_input_cost_per_million" not in model
    assert model["pricing_metadata"]["as_of"] == "2026-12-19"
    assert model["pricing_metadata"]["source_url"] == (
        f"https://docs.mistral.ai/models/{page}"
    )


@pytest.mark.parametrize(
    "model_id,input_rate,cached_rate,output_rate",
    [
        ("mistral-5-flash", 0.21, 0.025, 0.6),
        ("mistral-5-0-flash", 0.21, 0.025, 0.6),
        ("mistral-5-nano", 0.105, 0.0125, 0.3),
        ("mistral-5-0-nano", 0.105, 0.0125, 0.3),
    ],
)
def test_mistral_5_price_rows_carry_their_printed_source(
    model_id, input_rate, cached_rate, output_rate
):
    model = apply_public_pricing({"provider": "mistral", "model": model_id})

    assert model["input_cost_per_million"] == input_rate
    assert model["cached_input_cost_per_million"] == cached_rate
    assert model["output_cost_per_million"] == output_rate
    assert model["pricing_metadata"]["as_of"] == "2026-12-18"
    assert model["pricing_metadata"]["source_url"] == (
        "https://docs.mistral.ai/inference/pricing"
    )


def _clock(monkeypatch, day):
    from datetime import datetime

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(day.year, day.month, day.day, tzinfo=tz)

    monkeypatch.setattr("llm_preflight.clock.datetime", Clock)


_GEMINI_4 = [
    "gemini-4-argon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-helium",
]


@pytest.mark.parametrize("name", _GEMINI_4)
def test_gemini_4_cache_write_rate_starts_2027_01_12(monkeypatch, name):
    row = {"provider": "gemini", "model": name}
    base = PUBLIC_PRICING[("gemini", name)][0]
    _clock(monkeypatch, date(2027, 1, 11))
    before = apply_public_pricing(row)
    _clock(monkeypatch, date(2027, 1, 12))
    after = apply_public_pricing(row)

    assert "cache_write_input_cost_per_million" not in before
    assert after["cache_write_input_cost_per_million"] == pytest.approx(base * 1.25)
    for field in (
        "input_cost_per_million",
        "output_cost_per_million",
        "cached_input_cost_per_million",
    ):
        assert after[field] == before[field]


def test_gemini_4_write_billing_lists_every_row_that_starts_charging():
    listed = BUNDLED_REQUEST_LISTS["gemini_4_cache_writes"]
    starting = {
        name: row["change"]["from"]
        for (provider, name), row in BUNDLED_PRICES.items()
        if provider == "gemini"
        and "cache_write_input_cost_per_million" in row.get("change", {})
    }

    for name, day in starting.items():
        assert name.startswith(listed["prefix"]) or name in listed["models"], name
        assert day == listed["billed_from"], name


@pytest.mark.parametrize(
    "name", ["gemini-3.1-flash-lite", "gemini-3.1-pro-preview", "gemini-3.6-flash"]
)
def test_gemini_3_rows_get_no_cache_write_rate(monkeypatch, name):
    _clock(monkeypatch, date(2027, 2, 1))
    priced = apply_public_pricing({"provider": "gemini", "model": name})

    assert "cache_write_input_cost_per_million" not in priced


def test_flash_price_change_still_applies_2027_01_01(monkeypatch):
    row = {"provider": "gemini", "model": "gemini-3.6-flash"}
    _clock(monkeypatch, date(2026, 12, 31))
    before = apply_public_pricing(row)
    _clock(monkeypatch, date(2027, 1, 1))
    after = apply_public_pricing(row)

    assert before["input_cost_per_million"] != 1.5
    assert (
        after["input_cost_per_million"],
        after["output_cost_per_million"],
        after["cached_input_cost_per_million"],
    ) == (1.5, 7.5, 0.15)


def _carbon(monkeypatch, day):
    _clock(monkeypatch, day)
    return apply_public_pricing({"provider": "gemini", "model": "gemini-4-carbon"})


_UNCACHED = {"input_tokens": 1000, "output_tokens": 100}


def test_gemini_4_unreported_writes_leave_price_unknown_from_2027_01_12(monkeypatch):
    assert sample_cost_evidence(_UNCACHED, _carbon(monkeypatch, date(2027, 1, 12))) == (
        None,
        False,
        True,
    )
    cost, missing_usage, missing_price = sample_cost_evidence(
        _UNCACHED, _carbon(monkeypatch, date(2027, 1, 11))
    )
    assert cost == pytest.approx(0.004 + 0.002)
    assert (missing_usage, missing_price) == (False, False)


def test_gemini_helium_unreported_writes_leave_price_unknown_from_2027_01_12(
    monkeypatch,
):
    _clock(monkeypatch, date(2027, 1, 12))
    helium = apply_public_pricing({"provider": "gemini", "model": "gemini-helium"})

    assert helium["cache_write_input_cost_per_million"] == 1.875
    assert sample_cost_evidence(_UNCACHED, helium) == (None, False, True)


def test_gemini_4_unbundled_id_with_own_write_rate_stays_unpriced(monkeypatch):
    _clock(monkeypatch, date(2027, 1, 12))
    owner = apply_public_pricing(
        {
            "provider": "gemini",
            "model": "gemini-4-xenon",
            "input_cost_per_million": 2,
            "output_cost_per_million": 10,
            "cache_write_input_cost_per_million": 2.5,
        }
    )

    assert sample_cost_evidence(
        {"input_tokens": 10_000, "output_tokens": 100}, owner
    ) == (None, False, True)


def test_gemini_4_fully_cached_sample_stays_priced(monkeypatch):
    sample = {**_UNCACHED, "cached_input_tokens": 1000}

    _, _, missing_price = sample_cost_evidence(
        sample, _carbon(monkeypatch, date(2027, 1, 12))
    )

    assert missing_price is False


def test_gemini_4_explicit_zero_writes_stay_priced(monkeypatch):
    sample = {**_UNCACHED, "cache_write_input_tokens": 0}

    cost, _, missing_price = sample_cost_evidence(
        sample, _carbon(monkeypatch, date(2027, 1, 12))
    )

    assert missing_price is False
    assert cost == pytest.approx(0.006)


def test_gemini_4_owner_write_rate_does_not_make_the_write_count_known(monkeypatch):
    _clock(monkeypatch, date(2027, 1, 12))
    owner = apply_public_pricing(
        {
            "provider": "gemini",
            "model": "gemini-4-carbon",
            "input_cost_per_million": 4,
            "output_cost_per_million": 20,
            "cache_write_input_cost_per_million": 5,
        }
    )

    assert sample_cost_evidence(_UNCACHED, owner) == (None, False, True)
    reported = {**_UNCACHED, "cache_write_input_tokens": 0}
    assert sample_cost_evidence(reported, owner)[2] is False


def test_gemini_4_owner_tier_write_rate_does_not_make_the_write_count_known(
    monkeypatch,
):
    _clock(monkeypatch, date(2027, 1, 12))
    owner = apply_public_pricing(
        {
            "provider": "gemini",
            "model": "gemini-4-carbon",
            "input_cost_per_million": 4,
            "output_cost_per_million": 20,
            "pricing_metadata": {"source": "user override", "as_of": "2026-12-12"},
            "pricing_tiers": [
                {
                    "up_to_input_tokens": 200000,
                    "input_cost_per_million": 4,
                    "output_cost_per_million": 20,
                    "cache_write_input_cost_per_million": 5,
                }
            ],
        }
    )

    assert sample_cost_evidence(_UNCACHED, owner) == (None, False, True)


_OWNER_PRICES = {"input_cost_per_million": 4, "output_cost_per_million": 20}
_OWNER_TIER = {
    "up_to_input_tokens": 200000,
    **_OWNER_PRICES,
    "cache_write_input_cost_per_million": 5,
}


@pytest.mark.parametrize(
    "write_rate",
    [
        {"cache_write_input_cost_per_million": 5},
        {"pricing_tiers": [_OWNER_TIER]},
    ],
    ids=["model", "tier"],
)
def test_gemini_4_owner_write_rate_counts_only_from_the_billing_date(
    monkeypatch, write_rate
):
    row = {"provider": "gemini", "model": "gemini-4-carbon", **_OWNER_PRICES}
    _clock(monkeypatch, date(2027, 1, 11))
    before = apply_public_pricing({**row, **write_rate})
    cost, _, missing_price = sample_cost_evidence(_UNCACHED, before)
    assert missing_price is False and cost == pytest.approx(0.004 + 0.002)

    _clock(monkeypatch, date(2027, 1, 12))
    after = apply_public_pricing({**row, **write_rate})
    assert sample_cost_evidence(_UNCACHED, after) == (None, False, True)


def test_gemini_4_bundled_row_with_only_an_owner_write_rate_counts_from_the_date(
    monkeypatch,
):
    row = {
        "provider": "gemini",
        "model": "gemini-4-carbon",
        "cache_write_input_cost_per_million": 5.0,
    }
    for day in (date(2026, 12, 12), date(2027, 1, 11)):
        _clock(monkeypatch, day)
        cost, _, missing_price = sample_cost_evidence(
            _UNCACHED, apply_public_pricing(row)
        )
        assert missing_price is False and cost == pytest.approx(0.004 + 0.002)

    _clock(monkeypatch, date(2027, 1, 12))
    assert sample_cost_evidence(_UNCACHED, apply_public_pricing(row)) == (
        None,
        False,
        True,
    )


def test_gemini_3_owner_write_rate_stays_priced(monkeypatch):
    _clock(monkeypatch, date(2027, 1, 12))
    owner = apply_public_pricing(
        {
            "provider": "gemini",
            "model": "gemini-3.5-flash",
            **_OWNER_PRICES,
            "cache_write_input_cost_per_million": 5,
        }
    )

    assert sample_cost_evidence(_UNCACHED, owner)[2] is False


def test_gemini_4_owner_price_skips_unreported_write_rule(monkeypatch):
    _clock(monkeypatch, date(2027, 1, 12))
    owner = apply_public_pricing(
        {
            "provider": "gemini",
            "model": "gemini-4-carbon",
            "input_cost_per_million": 5,
            "output_cost_per_million": 20,
        }
    )

    _, _, missing_price = sample_cost_evidence(_UNCACHED, owner)

    assert missing_price is False


def test_owner_price_warning_names_second_entry():
    models = [
        {"provider": "openai", "model": "gpt-4.1", "name": "route-a"},
        {
            "provider": "openai",
            "model": "gpt-4.1",
            "name": "route-b",
            "cached_input_cost_per_million": 0.9,
        },
    ]

    warnings = _owner_warnings(models)

    assert [(w["code"], w["name"]) for w in warnings] == [
        ("owner_price_ignored", "route-b")
    ]


def test_minimax_m4_highspeed_uses_the_published_rates():
    from llm_preflight.pricing import apply_public_pricing

    priced = apply_public_pricing(
        {"provider": "minimax", "model": "MiniMax-M4-Highspeed"}
    )

    assert priced["input_cost_per_million"] == 1.6
    assert priced["output_cost_per_million"] == 6.2
    assert priced["cached_input_cost_per_million"] == 0.1
    assert "pricing_tiers" not in priced
    assert "cache_write_input_cost_per_million" not in priced
    assert priced["pricing_metadata"]["source_url"] == (
        "https://platform.minimax.io/docs/pricing/overview"
    )


def test_refreshed_price_rows_stay_fresh_for_the_release_window():
    rows = {
        "openai": ("gpt-6.3-astra",),
        "anthropic": (
            "claude-mythos-5",
            "claude-mythos-5-1",
            "claude-sonnet-5-5",
            "claude-haiku-5-5",
            "claude-haiku-4-5-20251001",
        ),
        "deepseek": (
            "deepseek-flash",
            "deepseek-v4-flash",
            "deepseek-v4-flash-vision-exp",
            "deepseek-v4-pro",
        ),
        "qwen": (
            "qwen4-max",
            "qwen3.8-max",
            "qwen3.8-flash",
            "qwen3.7-plus",
            "qwen4-35b-a3b",
        ),
        "minimax": (
            "MiniMax-M3.1-Flash",
            "MiniMax-M3",
            "MiniMax-M4",
            "MiniMax-M4-Highspeed",
        ),
        "meta": (
            "muse-wonder-1.0",
            "muse-spark-1.3",
            "muse-spark-1.2",
            "muse-spark-1.1",
            "muse-ember-1.0",
            "muse-ember-1.1",
        ),
    }
    keys = [(provider, model) for provider, names in rows.items() for model in names]
    assert len(keys) == 25
    assert all(key in PUBLIC_PRICING for key in keys)
    models = [
        apply_public_pricing({"provider": provider, "model": model})
        for provider, model in keys
    ]

    def summary(today):
        report = pricing_coverage_report(
            models, today=today, require_current_pricing=True
        )
        return report["summary"]["priced"], report["summary"]["stale"]

    assert summary(date(2027, 1, 22)) == (25, 0)
    assert summary(date(2027, 1, 23)) == (0, 25)


@pytest.mark.parametrize(
    ("source", "stated"), [("official snapshot", False), (None, True)]
)
def test_only_a_bundled_null_write_rate_states_no_rate(source, stated):
    model = {"cache_write_input_cost_per_million": None}
    if source:
        model["pricing_metadata"] = {"source": source}

    assert sets_write_rate(model) is stated


@pytest.mark.parametrize(
    ("provider", "model_id", "cached_rate"),
    [
        ("anthropic", "claude-opus-5-6", 0.2),
        ("anthropic", "claude-sonnet-5-6", 0.1),
        ("openai", "gpt-6.2-cyber", 4.0),  # the rate above 272,000 input tokens
    ],
)
def test_a_cached_prompt_is_charged_at_the_cached_rate(provider, model_id, cached_rate):
    from llm_preflight.pricing import apply_public_pricing, estimate_sample_cost

    model = apply_public_pricing({"provider": provider, "model": model_id})
    sample = {
        "input_tokens": 1_000_000,
        "cached_input_tokens": 1_000_000,
        "output_tokens": 0,
    }

    assert estimate_sample_cost(sample, model) == pytest.approx(cached_rate)


RATE_FIELDS = [
    "input_cost_per_million",
    "output_cost_per_million",
    "cached_input_cost_per_million",
    "cache_write_input_cost_per_million",
]


@pytest.mark.parametrize("rate", [1, 0])
def test_largest_usable_token_count_is_priced(rate):
    model = {
        "input_cost_per_million": rate,
        "output_cost_per_million": rate,
        "cached_input_cost_per_million": rate,
        "cache_write_input_cost_per_million": rate,
    }
    usage = {"input_tokens": 2**53, "output_tokens": 0}

    cost, missing_usage, _ = sample_cost_evidence(usage, model)
    assert (cost, missing_usage) == (rate * 2**53 / 1_000_000, False)

    for field, count in (
        ("input_tokens", 2**53 + 1),
        ("output_tokens", 2**53 + 1),
        ("cached_input_tokens", 10**400),
        ("cache_write_input_tokens", 10**400),
    ):
        cost, missing_usage, _ = sample_cost_evidence({**usage, field: count}, model)
        assert (cost, missing_usage) == (None, True), field


def _own_model(**fields):
    return {
        "provider": "openai_compatible",
        "model": "priced-model",
        "base_url": "https://llm.example.test/v1",
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
        **fields,
    }


@pytest.mark.parametrize("in_tier", [False, True], ids=["model", "tier"])
@pytest.mark.parametrize("field", RATE_FIELDS)
@pytest.mark.parametrize(
    "value",
    ["5", "", float("nan"), float("inf"), -1, True, 10**400],
    ids=["text", "empty", "nan", "inf", "negative", "bool", "huge"],
)
def test_price_in_use_must_be_a_finite_number(value, field, in_tier):
    fields = {field: value}
    if in_tier:
        tier = {"input_cost_per_million": 1, "output_cost_per_million": 2, **fields}
        fields = {"pricing_tiers": [tier]}
    where = f"pricing_tiers[0].{field}" if in_tier else field

    with pytest.raises(ValueError) as refusal:
        resolve_models({"models": [_own_model(**fields)]})

    assert str(refusal.value) == (
        f"model 'priced-model': {where} must be a finite number of zero or more"
    )


@pytest.mark.parametrize("value", [None, 0, 0.0])
def test_null_and_zero_prices_are_accepted(value):
    fields = dict.fromkeys(RATE_FIELDS, value)

    (model,) = resolve_models({"models": [_own_model(**fields)]})

    assert [model[key] for key in RATE_FIELDS] == [value] * 4


def test_null_tier_price_counts_as_unknown():
    tier = {"input_cost_per_million": None, "output_cost_per_million": 2}
    models = resolve_models({"models": [_own_model(pricing_tiers=[tier])]})

    report = pricing_coverage_report(models)

    assert report["ok"] is False


_RATES = {"input_cost_per_million": 1, "output_cost_per_million": 2}
_LIMITED = {"up_to_input_tokens": 1000, **_RATES}
_REVIEWED = {"source": "user override", "as_of": "2026-08-14"}


def _reviewed_coverage(prices):
    unpriced = {key: value for key, value in _own_model().items() if key not in _RATES}
    model = {**unpriced, **prices}
    return pricing_coverage_report(
        resolve_models({"models": [{**model, "pricing_metadata": _REVIEWED}]}),
        today=date(2026, 8, 14),
        require_current_pricing=True,
    )


@pytest.mark.parametrize(
    "prices",
    [
        {"pricing_tiers": [_LIMITED]},
        {"pricing_tiers": [_LIMITED, {**_LIMITED, "up_to_input_tokens": 2000}]},
        {"pricing_tiers": [_LIMITED], "input_cost_per_million": 1},
        {
            "pricing_tiers": [_LIMITED],
            "input_cost_per_million": None,
            "output_cost_per_million": None,
        },
    ],
    ids=["one-tier", "two-tiers", "own-input-only", "own-prices-null"],
)
def test_limited_last_tier_without_own_price_is_unknown(prices):
    report = _reviewed_coverage(prices)

    assert report["models"][0]["status"] == "unknown"
    assert report["enforcement_ok"] is False


@pytest.mark.parametrize(
    "prices",
    [
        {"pricing_tiers": [_LIMITED], **_RATES},
        {
            "pricing_tiers": [_LIMITED],
            "input_cost_per_million": 0,
            "output_cost_per_million": 0,
        },
        {"pricing_tiers": [_RATES]},
        {"pricing_tiers": [{**_RATES, "up_to_input_tokens": None}]},
    ],
    ids=["own-prices", "own-prices-zero", "limit-absent", "limit-null"],
)
def test_open_range_with_a_price_stays_priced(prices):
    report = _reviewed_coverage(prices)

    assert report["models"][0]["status"] == "priced"


@pytest.mark.parametrize(
    "route",
    [{}, {"provider": "openrouter", "model": "vendor/song", "base_url": None}],
    ids=["openai-compatible", "openrouter-user-override"],
)
def test_limited_last_tier_advice_names_the_two_fixes(route):
    report = _reviewed_coverage({**route, "pricing_tiers": [_LIMITED]})

    assert report["models"][0]["remediation"] == (
        "set input_cost_per_million and output_cost_per_million, "
        "or remove the last limit"
    )


_TODAY = date(2026, 8, 14)
_OWN = ("input_cost_per_million", "output_cost_per_million")
_SET_OWN = "set input_cost_per_million and output_cost_per_million"
_REMOVE_LIMIT = "remove the last limit"
_REFRESH = "refresh the OpenRouter catalog price"
_REVIEW = (
    "add a reviewed direct-provider price override or update the official snapshot"
)
_FILL_TIERS = (
    "replace each null input_cost_per_million and output_cost_per_million "
    "in pricing_tiers with a rate"
)
_ROUTES = {
    "openrouter-override": ("openrouter", "user override"),
    "openrouter-catalog": ("openrouter", "live catalog"),
    "compatible": ("openai_compatible", "user override"),
}


def _routed(route, prices):
    provider, source = _ROUTES[route]
    return {
        "provider": provider,
        "model": "vendor/song",
        "pricing_metadata": {"source": source, "as_of": _TODAY.isoformat()},
        **prices,
    }


def _coverage(model, today=_TODAY):
    report = pricing_coverage_report([model], today, require_current_pricing=True)
    return report["models"][0]


def _after_null_tiers(own, limited):
    """The advice expected once the null tier rates have a value."""
    if limited and own == "no-own-prices":
        return f"{_SET_OWN}, or {_REMOVE_LIMIT}"
    return None


_NULL_TIER_CASES = [
    pytest.param(route, nulls, limited, own, id=f"{route}-{name}-{limited}-{own}")
    for route in _ROUTES
    for name, nulls in (
        ("input", _OWN[:1]),
        ("output", _OWN[1:]),
        ("both", _OWN),
    )
    for limited in (True, False)
    for own in ("own-prices", "no-own-prices")
]


def _null_tier_model(route, nulls, limited, own):
    tier = {**(_LIMITED if limited else _RATES), **dict.fromkeys(nulls)}
    return _routed(
        route, {"pricing_tiers": [tier], **(_RATES if own == "own-prices" else {})}
    )


def _advice_options(model):
    """Every way of following the advice, each as the model it leads to."""
    advice = _coverage(model)["remediation"]
    if advice.startswith(_FILL_TIERS):
        tiers = [
            {key: 1 if value is None else value for key, value in tier.items()}
            for tier in model["pricing_tiers"]
        ]
        filled = {**model, "pricing_tiers": tiers}
        if advice == _FILL_TIERS:
            return [filled]
        assert advice.startswith(f"{_FILL_TIERS}; then ")
        return _advice_options(filled)
    if advice.startswith(_SET_OWN):
        options = [{**model, **_RATES}]
        if advice.endswith(f", or {_REMOVE_LIMIT}"):
            *tiers, last = model["pricing_tiers"]
            unlimited = {k: v for k, v in last.items() if k != "up_to_input_tokens"}
            options.append({**model, "pricing_tiers": [*tiers, unlimited]})
        return options
    if advice == _REFRESH:
        listed = {"provider": "openrouter", "model": model["model"], **_RATES}
        (refreshed,), _ = apply_live_catalog_pricing([model], [listed], _TODAY)
        return [refreshed]
    assert advice == _REVIEW
    return [{**model, **_RATES}]


def test_unknown_user_override_openrouter_advice_sets_own_prices():
    model = _routed("openrouter-override", {})

    assert _coverage(model)["remediation"] == _SET_OWN
    assert _coverage({**model, **_RATES})["status"] == "priced"


@pytest.mark.parametrize("route,nulls,limited,own", _NULL_TIER_CASES)
def test_null_tier_rate_advice_names_the_rate(route, nulls, limited, own):
    model = _null_tier_model(route, nulls, limited, own)

    assert _coverage(model)["status"] == "unknown"
    then = _after_null_tiers(own, limited)
    expected = f"{_FILL_TIERS}; then {then}" if then else _FILL_TIERS
    assert _coverage(model)["remediation"] == expected


@pytest.mark.parametrize(
    "limit,then",
    [({}, _REFRESH), ({"up_to_input_tokens": 1000}, _SET_OWN)],
    ids=["no-limit", "limit"],
)
def test_one_null_and_one_absent_tier_rate_advice(limit, then):
    tier = {"input_cost_per_million": None, **limit}
    model = _routed("openrouter-catalog", {"pricing_tiers": [tier]})

    assert _coverage(model)["remediation"] == f"{_FILL_TIERS}; then {then}"
    statuses = [_coverage(option)["status"] for option in _advice_options(model)]
    assert statuses == ["priced"]


@pytest.mark.parametrize(
    "model",
    [_routed(route, {}) for route in _ROUTES]
    + [_routed(route, {"pricing_tiers": [_LIMITED]}) for route in _ROUTES]
    + [_null_tier_model(*case.values) for case in _NULL_TIER_CASES],
)
def test_following_unknown_price_advice_makes_the_model_priced(model):
    statuses = [_coverage(option)["status"] for option in _advice_options(model)]

    assert statuses == ["priced"] * len(statuses)


def test_limited_tier_without_rates_is_not_told_to_remove_the_limit():
    model = _routed("compatible", {"pricing_tiers": [{"up_to_input_tokens": 1000}]})

    assert _coverage(model)["remediation"] == _SET_OWN


def test_stale_user_override_openrouter_advice_does_not_refresh():
    model = _routed("openrouter-override", _RATES)
    later = date(2026, 10, 1)

    entry = _coverage(model, later)

    assert entry["status"] == "stale"
    assert entry["remediation"] == (
        "refresh the reviewed user override or set a newer as-of date"
    )
    reviewed = {
        **model,
        "pricing_metadata": {"source": "user override", "as_of": later.isoformat()},
    }
    assert _coverage(reviewed, later)["status"] == "priced"


def test_stale_live_catalog_openrouter_advice_still_refreshes():
    model = _routed("openrouter-catalog", _RATES)

    assert _coverage(model, date(2026, 10, 1))["remediation"] == _REFRESH


def test_unknown_openrouter_advice_without_an_override_still_refreshes():
    assert _coverage(_routed("openrouter-catalog", {}))["remediation"] == _REFRESH


@pytest.mark.parametrize("source", ["live catalog", "openrouter routed"])
def test_refresh_drops_a_catalog_price_the_catalog_no_longer_states(source):
    saved = {
        "provider": "openrouter",
        "model": "vendor/song",
        "input_cost_per_million": 0,
        "output_cost_per_million": 0,
        "cached_input_cost_per_million": 0,
        "pricing_metadata": {"source": source},
    }
    listed = {"provider": "openrouter", "model": "vendor/song"}

    (model,), changes = apply_live_catalog_pricing([saved], [listed])

    assert "input_cost_per_million" not in model
    assert "output_cost_per_million" not in model
    assert "cached_input_cost_per_million" not in model
    assert model["pricing_metadata"] == {"source": "unknown"}
    assert changes == [
        {
            "provider": "openrouter",
            "model": "vendor/song",
            "before": (0, 0),
            "after": (None, None),
        }
    ]


@pytest.mark.parametrize(
    "metadata,catalog_model",
    [
        ({"source": "user override"}, "vendor/song"),
        ({"source": "contract"}, "vendor/song"),
        (None, "vendor/song"),
        ({"source": "openrouter routed"}, "vendor/other"),
    ],
)
def test_refresh_keeps_owner_prices_and_unlisted_models(metadata, catalog_model):
    saved = {
        "provider": "openrouter",
        "model": "vendor/song",
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
        **({"pricing_metadata": metadata} if metadata else {}),
    }
    listed = {"provider": "openrouter", "model": catalog_model}

    (model,), changes = apply_live_catalog_pricing([saved], [listed])

    assert model["input_cost_per_million"] == 1
    assert model["output_cost_per_million"] == 2
    assert changes == []


def _limited(*limits):
    """A tier per limit; ``...`` leaves the limit out."""
    rates = {"input_cost_per_million": 1, "output_cost_per_million": 2}
    return [
        dict(rates) if limit is ... else {"up_to_input_tokens": limit, **rates}
        for limit in limits
    ]


_LAST_ONLY = "may be left out only in the last tier"
_NOT_HIGHER = "must be higher than the tier before it"


@pytest.mark.parametrize(
    ("limits", "index", "message"),
    [
        ((..., 100), 0, _LAST_ONLY),
        ((None, 100), 0, _LAST_ONLY),
        ((100, None, 200), 1, _LAST_ONLY),
        ((200, 100), 1, _NOT_HIGHER),
        ((100, 100), 1, _NOT_HIGHER),
        ((100, 300, 200, None), 2, _NOT_HIGHER),
    ],
    ids=["missing", "null", "middle-null", "falling", "equal", "middle-falling"],
)
def test_tier_limits_must_rise_and_only_the_last_may_be_left_out(
    limits, index, message
):
    with pytest.raises(ValueError) as refusal:
        resolve_models({"models": [_own_model(pricing_tiers=_limited(*limits))]})

    assert str(refusal.value) == (
        f"model 'priced-model': pricing_tiers[{index}].up_to_input_tokens {message}"
    )


@pytest.mark.parametrize(
    "limit",
    [0, -1, 1.5, True, "100", float("nan"), float("inf"), 10**400],
    ids=["zero", "negative", "fraction", "bool", "text", "nan", "inf", "huge"],
)
def test_tier_limit_must_be_a_positive_whole_number(limit):
    with pytest.raises(ValueError) as refusal:
        resolve_models({"models": [_own_model(pricing_tiers=_limited(limit))]})

    assert str(refusal.value) == (
        "model 'priced-model': pricing_tiers[0].up_to_input_tokens "
        "must be a whole number of one or more"
    )


@pytest.mark.parametrize(
    "limits",
    [(...,), (None,), (100,), (100, 200), (100000.0, None), (1, 2, ...)],
)
def test_rising_tier_limits_are_accepted(limits):
    tiers = _limited(*limits)

    (model,) = resolve_models({"models": [_own_model(pricing_tiers=tiers)]})

    assert model["pricing_tiers"] == tiers


@pytest.mark.parametrize(
    "tiers",
    [_limited(200, 100), [{**_limited(100)[0], "input_cost_per_million": "5"}]],
    ids=["unordered", "text-rate"],
)
def test_replaced_tier_list_only_warns(tiers):
    models = [{"provider": "openai", "model": "gpt-4.1", "pricing_tiers": tiers}]

    resolved = resolve_models({"models": models})

    assert "pricing_tiers" not in resolved[0]
    warnings = owner_price_warnings(models, resolved)
    assert [w["code"] for w in warnings] == ["owner_price_ignored"]


def _long_listing(input_rate=1, long_rate=3, **metadata):
    """A live catalog row with a dearer price above 100 tokens."""
    rates = {"input_cost_per_million": input_rate, "output_cost_per_million": 2}
    return {
        "provider": "openrouter",
        "model": "vendor/long",
        **rates,
        "pricing_tiers": [
            {"up_to_input_tokens": 100, **rates},
            {
                **rates,
                "input_cost_per_million": long_rate,
                "cached_input_cost_per_million": long_rate,
            },
        ],
        "pricing_metadata": {"source": "openrouter routed", "prompt_sizes": "all"},
    }


def _saved_long(source="live catalog", **extra):
    return {
        "provider": "openrouter",
        "model": "vendor/long",
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
        "pricing_metadata": {"source": source, "prompt_sizes": "all"},
        **extra,
    }


def test_reported_cost_above_the_size_uses_the_listed_rate():
    saved = _saved_long(cached_input_cost_per_million=0.5)
    (model,), _ = apply_live_catalog_pricing([saved], [_long_listing()])
    usage = {"output_tokens": 0, "cached_input_tokens": 50}

    short = estimate_sample_cost({"input_tokens": 100, **usage}, model)
    long = estimate_sample_cost({"input_tokens": 101, **usage}, model)

    assert short == pytest.approx((50 * 1 + 50 * 0.5) / 1_000_000)
    assert long == pytest.approx(101 * 3 / 1_000_000)


def test_refresh_adds_replaces_and_removes_tiers():
    listing = _long_listing()
    flat = {key: value for key, value in listing.items() if key != "pricing_tiers"}
    old = [{"input_cost_per_million": 9, "output_cost_per_million": 9}]

    (added,), _ = apply_live_catalog_pricing([_saved_long()], [listing])
    (replaced,), _ = apply_live_catalog_pricing(
        [_saved_long(pricing_tiers=old)], [listing]
    )
    (removed,), _ = apply_live_catalog_pricing([_saved_long(pricing_tiers=old)], [flat])
    (kept,), _ = apply_live_catalog_pricing(
        [_saved_long("user override", pricing_tiers=old)], [listing]
    )

    assert added["pricing_tiers"] == listing["pricing_tiers"]
    assert added["pricing_metadata"]["prompt_sizes"] == "all"
    assert replaced["pricing_tiers"] == listing["pricing_tiers"]
    assert "pricing_tiers" not in removed
    assert kept["pricing_tiers"] == old


def test_refresh_reports_a_tier_only_change():
    listing = _long_listing()
    saved = _saved_long()

    _, changes = apply_live_catalog_pricing([saved], [listing])
    (current,), _ = apply_live_catalog_pricing([saved], [listing])
    _, unchanged = apply_live_catalog_pricing([current], [listing])

    assert changes == [
        {
            "provider": "openrouter",
            "model": "vendor/long",
            "before": (1, 2),
            "after": (1, 2),
            "pricing_tiers": {"before": None, "after": listing["pricing_tiers"]},
        }
    ]
    assert unchanged == []


def test_pricing_check_warns_for_unread_prompt_sizes():
    model = _saved_long()
    model["pricing_metadata"] = {"source": "live catalog", "as_of": "2026-10-16"}

    report = pricing_coverage_report([model], today=date(2026, 10, 16))

    assert report["models"][0]["status"] == "priced"
    assert report["models"][0]["remediation"] == "refresh the OpenRouter catalog price"
    assert [warning["code"] for warning in report["warnings"]] == [
        "prompt_sizes_unread"
    ]
    assert pricing_check_passes(report, strict=True)


def test_pricing_check_warns_for_unread_hours():
    model = _saved_long()
    model["model"] = "minimax/minimax-m3.1-flash"
    model["pricing_metadata"] = {"source": "live catalog", "as_of": "2026-10-16"}

    report = pricing_coverage_report([model], today=date(2026, 10, 16))

    assert report["models"][0]["status"] == "priced"
    assert report["models"][0]["remediation"] == "refresh the OpenRouter catalog price"
    assert [warning["code"] for warning in report["warnings"]] == ["hours_unread"]
    assert pricing_check_passes(report, strict=True)


def _hour_listing():
    """What the catalog reads for a model with dearer hours."""
    rates = {"input_cost_per_million": 3, "output_cost_per_million": 4}
    return {
        "provider": "openrouter",
        "model": "vendor/long",
        **rates,
        "pricing_tiers": [{**rates, "cached_input_cost_per_million": 3}],
        "pricing_metadata": {"source": "openrouter routed", "prompt_sizes": "all"},
    }


def test_reported_cached_tokens_cost_the_dearest_hour_rate():
    saved = _saved_long(cached_input_cost_per_million=0.1)
    (model,), _ = apply_live_catalog_pricing([saved], [_hour_listing()])
    usage = {"input_tokens": 100, "output_tokens": 0, "cached_input_tokens": 100}

    assert estimate_sample_cost(usage, model) == pytest.approx(100 * 3 / 1_000_000)


def test_refresh_removes_hour_tiers_when_the_listing_has_none():
    (timed,), _ = apply_live_catalog_pricing([_saved_long()], [_hour_listing()])
    flat = {**_hour_listing(), "input_cost_per_million": 1}
    del flat["pricing_tiers"]

    (model,), _ = apply_live_catalog_pricing([timed], [flat])

    assert "pricing_tiers" not in model
    assert model["input_cost_per_million"] == 1


def test_long_cache_writes_cost_at_least_the_listed_input_rate():
    saved = _saved_long(cache_write_input_cost_per_million=1.25)
    (listed,), _ = apply_live_catalog_pricing([saved], [_long_listing()])

    def writes(model, tokens):
        usage = {"input_tokens": tokens, "output_tokens": 0}
        return estimate_sample_cost(
            {**usage, "cache_write_input_tokens": tokens}, model
        ) * (1_000_000 / tokens)

    assert writes(listed, 100) == pytest.approx(1.25)
    assert writes(listed, 101) == pytest.approx(3)
    assert writes({**listed, "cache_write_input_cost_per_million": 4}, 101) == (
        pytest.approx(4)
    )
    for own in (
        {**listed, "pricing_metadata": {"source": "user override"}},
        {**listed, "pricing_metadata": {"source": "live catalog"}},
    ):
        assert writes(own, 101) == pytest.approx(1.25)


_WRITE = "cache_write_input_cost_per_million"


def _write_listing(rate):
    listing = _long_listing()
    listing[_WRITE] = rate
    listing["pricing_tiers"] = [
        {**tier, _WRITE: rate} for tier in listing["pricing_tiers"]
    ]
    return listing


def test_reported_writes_use_the_listed_rate():
    tier = {"output_cost_per_million": 10, "input_cost_per_million": 4, _WRITE: 5}
    listing = {
        "provider": "openrouter",
        "model": "openai/gpt-6.2-sol",
        "input_cost_per_million": 2,
        "output_cost_per_million": 10,
        _WRITE: 2.5,
        "pricing_tiers": [
            {
                "up_to_input_tokens": 272_000,
                "input_cost_per_million": 2,
                "output_cost_per_million": 10,
                _WRITE: 2.5,
            },
            tier,
        ],
        "pricing_metadata": {"source": "openrouter routed", "prompt_sizes": "all"},
    }
    saved = {**_saved_long(), "model": "openai/gpt-6.2-sol"}
    (model,), _ = apply_live_catalog_pricing([saved], [listing])
    usage = {
        "input_tokens": 300_000,
        "cache_write_input_tokens": 300_000,
        "output_tokens": 0,
    }

    assert estimate_sample_cost(usage, model) == pytest.approx(1.5)


def test_refresh_replaces_the_write_rate():
    saved = _saved_long(**{_WRITE: 9})

    (replaced,), _ = apply_live_catalog_pricing([saved], [_write_listing(2)])
    (kept,), _ = apply_live_catalog_pricing([saved], [_long_listing()])
    (owner,), _ = apply_live_catalog_pricing(
        [_saved_long("user override", **{_WRITE: 9})], [_write_listing(2)]
    )

    assert replaced[_WRITE] == 2
    assert kept[_WRITE] == 9
    assert owner[_WRITE] == 9


def test_refresh_reports_a_write_only_change():
    (current,), _ = apply_live_catalog_pricing([_saved_long()], [_write_listing(2)])
    listing = _write_listing(4)
    listing["pricing_tiers"] = current["pricing_tiers"]

    _, changes = apply_live_catalog_pricing([current], [listing])

    assert changes == [
        {
            "provider": "openrouter",
            "model": "vendor/long",
            "before": (1, 2),
            "after": (1, 2),
            _WRITE: {"before": 2, "after": 4},
        }
    ]


def test_pricing_check_warns_for_unread_cache_writes():
    model = _saved_long()
    model["model"] = "openai/long"
    model["pricing_metadata"] = {"source": "live catalog", "as_of": "2026-10-16"}

    report = pricing_coverage_report([model], today=date(2026, 10, 16))

    assert report["models"][0]["status"] == "priced"
    assert report["models"][0]["remediation"] == "refresh the OpenRouter catalog price"
    assert [warning["code"] for warning in report["warnings"]] == [
        "cache_writes_unread"
    ]
    assert pricing_check_passes(report, strict=True)


@pytest.mark.parametrize(
    ("saved_rate", "input_rate", "listed", "kept"),
    [(2.5, 4, None, 4), (9, 4, None, 9), (2.5, 4, 5, 5)],
    ids=["below-new-input", "above-new-input", "listed"],
)
def test_refresh_never_keeps_a_write_rate_below_the_new_input_rate(
    saved_rate, input_rate, listed, kept
):
    listing = _long_listing(input_rate=input_rate, long_rate=8)
    if listed:
        listing[_WRITE] = listed
    saved = _saved_long(**{_WRITE: saved_rate})

    (model,), (change,) = apply_live_catalog_pricing([saved], [listing])
    (owner,), _ = apply_live_catalog_pricing(
        [_saved_long("user override", **{_WRITE: saved_rate})], [listing]
    )

    assert model[_WRITE] == kept
    assert change.get(_WRITE) == (
        None if kept == saved_rate else {"before": saved_rate, "after": kept}
    )
    assert owner[_WRITE] == saved_rate


def _gemini_listing(monkeypatch, write="0.000000375"):
    pricing = {"prompt": "0.000002", "completion": "0.000012"}
    pricing["input_cache_write"] = write
    listing = {"data": [{"id": "google/gemini-x", "pricing": pricing}]}
    monkeypatch.setattr("llm_preflight.catalog._get_json", lambda *a, **k: listing)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")


def test_reported_gemini_writes_cost_input_plus_storage(monkeypatch):
    _gemini_listing(monkeypatch)
    (model,) = resolve_models(
        {"discovery": [{"provider": "openrouter", "limit": 1}], "models": []}
    )
    written = {
        "input_tokens": 1_000,
        "cache_write_input_tokens": 1_000,
        "output_tokens": 0,
    }

    assert estimate_sample_cost(written, model) == pytest.approx(0.002375)


@pytest.mark.parametrize(
    ("source", "rate"), [("live catalog", 2.375), ("user override", 0.375)]
)
def test_refresh_saves_the_gemini_write_rate(source, rate, monkeypatch):
    _gemini_listing(monkeypatch)
    live = discover_models({"provider": "openrouter", "limit": 1})
    saved = {
        "provider": "openrouter",
        "model": "google/gemini-x",
        "input_cost_per_million": 2,
        "output_cost_per_million": 12,
        "cache_write_input_cost_per_million": 0.375,
        "pricing_metadata": {"source": source},
    }

    (model,), _ = apply_live_catalog_pricing([saved], live)

    assert model["cache_write_input_cost_per_million"] == pytest.approx(rate)


def test_pricing_check_warns_for_a_saved_gemini_price():
    saved = {
        "provider": "openrouter",
        "model": "google/gemini-x",
        "input_cost_per_million": 2,
        "output_cost_per_million": 12,
        "pricing_metadata": {"source": "live catalog", "as_of": "2999-01-01"},
    }

    report = pricing_coverage_report([saved])

    assert "cache_writes_unread" in json.dumps(report)


def test_the_ledger_row_lists_the_price_fields_in_a_fixed_order():
    resolved = resolve_pricing(
        [
            {
                "provider": "openai",
                "model": "m",
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_tiers": [{"up_to_input_tokens": None}],
                "cache_write_input_cost_per_million": 3,
                "cached_input_cost_per_million": 0.5,
            }
        ],
        {"today": date(2026, 12, 27), "refreshed_at": "2026-12-27T00:00:00+00:00"},
    )

    assert list(resolved["ledger"][0]) == [
        "provider",
        "model",
        "input_cost_per_million",
        "output_cost_per_million",
        "source",
        "as_of",
        "refreshed_at",
        "source_url",
        "cached_input_cost_per_million",
        "cache_write_input_cost_per_million",
        "pricing_tiers",
        "pricing_metadata",
    ]


def test_a_withdrawn_catalog_price_reports_no_write_rate_change():
    model = {
        "provider": "openrouter",
        "model": "a/b",
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
        "cache_write_input_cost_per_million": 3,
        "pricing_metadata": {"source": "live catalog"},
    }
    listed_without_a_price = [{"provider": "openrouter", "model": "a/b"}]

    resolved = resolve_pricing(
        [model], {"catalog": listed_without_a_price, "today": date(2026, 12, 27)}
    )

    assert resolved["changes"] == [
        {
            "provider": "openrouter",
            "model": "a/b",
            "before": (1, 2),
            "after": (None, None),
        }
    ]


def _unreported_write_cost(model, input_tokens=3000, cached=None):
    sample = {
        "input_tokens": input_tokens,
        "output_tokens": 20,
        "cached_input_tokens": cached,
        "unreported_cache_write": True,
    }
    return estimate_sample_cost(sample, model)


_QWEN_OWNER_PRICE = {
    "provider": "qwen",
    "model": "qwen3.8-max",
    "input_cost_per_million": 2.0,
    "output_cost_per_million": 6.0,
    "cached_input_cost_per_million": 0.2,
}


@pytest.mark.parametrize(
    ("input_tokens", "cached", "priced"),
    [(1023, None, True), (1024, None, False), (3000, 3000, True), (3000, 2999, False)],
)
def test_unreported_write_needs_1024_tokens_not_all_cached(
    input_tokens, cached, priced
):
    cost = _unreported_write_cost(_QWEN_OWNER_PRICE, input_tokens, cached)

    assert (cost is not None) is priced


_TIERED_WRITE_RATES = [
    {"up_to_input_tokens": 2000, "cache_write_input_cost_per_million": 2.5},
    {"cache_write_input_cost_per_million": 2.0},
]


@pytest.mark.parametrize(
    ("price", "priced"),
    [
        ({"cache_write_input_cost_per_million": 2.0}, True),
        ({"cache_write_input_cost_per_million": 1.0}, True),
        ({"cache_write_input_cost_per_million": 2.5}, False),
        ({"pricing_tiers": _TIERED_WRITE_RATES}, True),
        ({"pricing_metadata": {"source": "live catalog", "prompt_sizes": "all"}}, True),
        ({"pricing_metadata": {"source": "live catalog"}}, False),
        ({}, False),
    ],
)
def test_unreported_write_is_priced_where_writes_cost_no_more_than_input(price, priced):
    cost = _unreported_write_cost({**_QWEN_OWNER_PRICE, **price})

    assert (cost is not None) is priced


_ERGO_RUNTIME = "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1"
_ERGO_USAGE = {"input_tokens": 2000, "output_tokens": 100}


def _bundled_ergo(model_id="global.amazon.ergo-1.0"):
    return apply_public_pricing(
        {"provider": "bedrock", "model": model_id, "base_url": _ERGO_RUNTIME}
    )


@pytest.mark.parametrize(
    "written", [{}, {"cache_write_input_tokens": None}], ids=["absent", "null"]
)
@pytest.mark.parametrize(
    ("model_id", "cost"),
    [("global.amazon.ergo-1.0", 0.0028), ("us.amazon.ergo-1.0", 0.00308)],
)
def test_ergo_unreported_writes_cost_the_write_rate(model_id, cost, written):
    sample = {**_ERGO_USAGE, **written}

    assert estimate_sample_cost(sample, _bundled_ergo(model_id)) == pytest.approx(cost)


@pytest.mark.parametrize(("cached", "cost"), [(1500, 0.00097), (2000, 0.00036)])
def test_ergo_unreported_writes_leave_cached_tokens_at_the_read_rate(cached, cost):
    sample = {**_ERGO_USAGE, "cached_input_tokens": cached}

    assert estimate_sample_cost(sample, _bundled_ergo()) == pytest.approx(cost)


@pytest.mark.parametrize(("written", "cost"), [(0, 0.0023), (1500, 0.002675)])
def test_ergo_reported_write_count_is_priced_as_before(written, cost):
    sample = {**_ERGO_USAGE, "cache_write_input_tokens": written}

    assert estimate_sample_cost(sample, _bundled_ergo()) == pytest.approx(cost)


def test_ergo_reply_cost_reaches_but_does_not_pass_the_all_written_cost():
    model = _bundled_ergo()
    all_written = {**_ERGO_USAGE, "cache_write_input_tokens": 2000}

    assert estimate_sample_cost(_ERGO_USAGE, model) == pytest.approx(
        estimate_sample_cost(all_written, model)
    )


def _refresh(tmp_path, monkeypatch, capsys, days_after, *flags):
    """The stale warnings `pricing-refresh` gives a bundled price of that age."""
    today = date.fromisoformat(PUBLIC_PRICING[("openai", "gpt-4.1")][2])
    monkeypatch.setattr(
        "llm_preflight.clock.today_utc", lambda: today + timedelta(days=days_after)
    )
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {"prompt": "hi", "models": [{"provider": "openai", "model": "gpt-4.1"}]}
        )
    )
    argv = ["llm-preflight", "pricing-refresh", str(config), "--offline", "--json"]
    monkeypatch.setattr(sys, "argv", [*argv, *flags])
    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr().out
    return code, [w["code"] for w in json.loads(out)["pricing_warnings"]] if out else []


@pytest.mark.parametrize(("days", "warned"), [(30, False), (31, True)])
def test_pricing_refresh_warns_after_30_days_by_default(
    tmp_path, monkeypatch, capsys, days, warned
):
    code, warnings = _refresh(tmp_path, monkeypatch, capsys, days)

    assert code == 0
    assert bool(warnings) is warned


@pytest.mark.parametrize(("age", "code"), [("0", 0), ("-1", 2)])
def test_pricing_refresh_accepts_a_maximum_age_of_zero(
    tmp_path, monkeypatch, capsys, age, code
):
    assert _refresh(tmp_path, monkeypatch, capsys, 0, "--max-age-days", age)[0] == code


_GPT_USAGE = {"input_tokens": 2000, "output_tokens": 100, "possible_cache_write": True}


def _bundled_openai(model_id="gpt-6.2-sol"):
    return apply_public_pricing({"provider": "openai", "model": model_id})


@pytest.mark.parametrize(
    ("written", "cost"),
    [({"cache_write_input_tokens": 0}, 0.005), ({}, 0.006)],
    ids=["reported zero", "absent"],
)
def test_gpt_reported_write_count_is_priced_as_before(written, cost):
    sample = {**_GPT_USAGE, **written}

    assert estimate_sample_cost(sample, _bundled_openai()) == pytest.approx(cost)


@pytest.mark.parametrize(("tokens", "cost"), [(1023, 0.003046), (1024, 0.00356)])
def test_gpt_unreported_writes_need_1024_tokens(tokens, cost):
    sample = {**_GPT_USAGE, "input_tokens": tokens}

    assert estimate_sample_cost(sample, _bundled_openai()) == pytest.approx(cost)


@pytest.mark.parametrize(("cached", "cost"), [(1500, 0.0024), (2000, 0.0012)])
def test_gpt_unreported_writes_leave_cached_tokens_at_the_read_rate(cached, cost):
    sample = {**_GPT_USAGE, "cached_input_tokens": cached}

    assert estimate_sample_cost(sample, _bundled_openai()) == pytest.approx(cost)


def test_gpt_unreported_writes_use_the_long_prompt_rate():
    sample = {**_GPT_USAGE, "input_tokens": 300_000}

    assert estimate_sample_cost(sample, _bundled_openai()) == pytest.approx(1.5015)


_OWN_GPT_PRICE = {
    "provider": "openai",
    "model": "gpt-6.2-sol",
    "input_cost_per_million": 2.0,
    "output_cost_per_million": 10.0,
    "cache_write_input_cost_per_million": 2.5,
}


@pytest.mark.parametrize(
    "model",
    [_OWN_GPT_PRICE, {"provider": "openai", "model": "gpt-5.5"}],
    ids=["owner price", "gpt-5.5"],
)
def test_gpt_unreported_write_rule_skips_other_prices(model):
    priced = apply_public_pricing(model)
    sample = dict(_GPT_USAGE)
    # A GPT-5.5 reply never carries the mark; an owner's price ignores it.
    if model["model"] == "gpt-5.5":
        del sample["possible_cache_write"]
    ordinary = estimate_sample_cost({**sample, "cache_write_input_tokens": 0}, priced)

    assert ordinary is not None
    assert estimate_sample_cost(sample, priced) == pytest.approx(ordinary)


def test_gpt_reply_cost_stays_within_the_planned_maximum():
    model = _bundled_openai()
    all_written = {**_GPT_USAGE, "cache_write_input_tokens": 2000}

    assert estimate_sample_cost(_GPT_USAGE, model) == pytest.approx(
        estimate_sample_cost(all_written, model)
    )


@pytest.mark.parametrize(
    ("author", "unread"),
    [("openai", True), ("anthropic", True), ("qwen", True), ("vendor", False)],
)
def test_a_catalog_price_without_a_write_rate_is_unread_per_author(author, unread):
    model = _saved_long()
    model["model"] = f"{author}/long"
    del model["pricing_metadata"]["prompt_sizes"]

    assert cache_writes_unread(model) is unread


def _catalog_gpt(source="live catalog", metadata=None, **prices):
    """An OpenRouter GPT price as a catalog refresh saves it."""
    return {
        "provider": "openrouter",
        "model": "openai/gpt-6.2-sol",
        "input_cost_per_million": 2.0,
        "output_cost_per_million": 10.0,
        "pricing_metadata": {"source": source, **(metadata or {})},
        **prices,
    }


_READ_IN_FULL = {"prompt_sizes": "all"}


@pytest.mark.parametrize("source", ["live catalog", "openrouter routed"])
@pytest.mark.parametrize(
    ("metadata", "rates", "cost"),
    [
        (_READ_IN_FULL, {_WRITE: 2.5}, 0.006),
        (_READ_IN_FULL, {}, 0.005),
        ({}, {}, None),
        ({}, {_WRITE: 2.5}, 0.006),
        (_READ_IN_FULL, {_WRITE: None}, None),
        (_READ_IN_FULL, {_WRITE: 1.0}, 0.005),
    ],
    ids=[
        "rate",
        "read in full, no rate",
        "older, no rate",
        "older, rate",
        "null rate",
        "rate below input",
    ],
)
def test_catalog_gpt_reply_without_a_write_count(source, metadata, rates, cost):
    model = _catalog_gpt(source, metadata, **rates)

    assert estimate_sample_cost(_GPT_USAGE, model) == (cost and pytest.approx(cost))


@pytest.mark.parametrize(("tokens", "cost"), [(2000, 0.006), (300_000, 1.5015)])
def test_discovered_gpt_reply_uses_the_listed_write_rate(tokens, cost, monkeypatch):
    listed = {
        "prompt": "0.000002",
        "completion": "0.00001",
        "input_cache_write": "0.0000025",
        "overrides": [
            {
                "min_prompt_tokens": 272_000,
                "prompt": "0.000004",
                "completion": "0.000015",
                "input_cache_write": "0.000005",
            }
        ],
    }
    payload = {"data": [{"id": "openai/gpt-6.2-sol", "pricing": listed}]}
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setattr("llm_preflight.catalog._get_json", lambda *_a: payload)
    (model,) = discover_models({"provider": "openrouter", "limit": 1})
    sample = {**_GPT_USAGE, "input_tokens": tokens}

    assert model["pricing_metadata"]["source"] == "openrouter routed"
    assert estimate_sample_cost(sample, model) == pytest.approx(cost)


@pytest.mark.parametrize(
    ("usage", "cost"),
    [
        ({"cache_write_input_tokens": 0}, 0.005),
        ({"cache_write_input_tokens": 1000}, 0.0055),
        ({"input_tokens": 1023}, 0.003046),
        ({"possible_cache_write": False}, 0.005),
        ({"cached_input_tokens": 2000}, 0.005),
    ],
    ids=["reported zero", "reported", "short", "cannot write", "fully cached"],
)
def test_catalog_gpt_rule_keeps_other_replies(usage, cost):
    model = _catalog_gpt(metadata=_READ_IN_FULL, **{_WRITE: 2.5})

    assert estimate_sample_cost({**_GPT_USAGE, **usage}, model) == pytest.approx(cost)


def test_catalog_gpt_rule_keeps_an_owner_price():
    model = _catalog_gpt("user override", **{_WRITE: 2.5})

    assert estimate_sample_cost(_GPT_USAGE, model) == pytest.approx(0.005)


@pytest.mark.parametrize("tokens", [1024, 2000, 300_000])
def test_catalog_gpt_cost_stays_within_the_planned_maximum(tokens):
    model = _catalog_gpt(metadata=_READ_IN_FULL, **{_WRITE: 2.5})
    sample = {**_GPT_USAGE, "input_tokens": tokens}
    all_written = {**sample, "cache_write_input_tokens": tokens}

    assert estimate_sample_cost(sample, model) == pytest.approx(
        estimate_sample_cost(all_written, model)
    )


@pytest.mark.parametrize(("metadata", "lacks"), [(_READ_IN_FULL, False), ({}, True)])
def test_no_write_rate_reason_skips_a_listing_read_in_full(metadata, lacks):
    (entry,) = resolve_pricing([_catalog_gpt(metadata=metadata)])["ledger"]

    assert lacks_rate_for_possible_write(_GPT_USAGE, entry) is lacks


_LISTED = {
    "provider": "openrouter",
    "model": "vendor/song",
    "input_cost_per_million": 1,
    "output_cost_per_million": 2,
}
_OWNER_PRICE = {
    "input_cost_per_million": 5,
    "output_cost_per_million": 10,
    "cached_input_cost_per_million": 4.0,
    "cache_write_input_cost_per_million": 6,
    "pricing_tiers": [
        {
            "up_to_input_tokens": 1000,
            "input_cost_per_million": 5,
            "output_cost_per_million": 10,
        },
        {"input_cost_per_million": 7, "output_cost_per_million": 14},
    ],
}


def _refreshed(prices):
    model = {"provider": "openrouter", "model": "vendor/song", **prices}
    (refreshed,), changes = apply_live_catalog_pricing([model], [_LISTED], _TODAY)
    return refreshed, changes


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"pricing_metadata": None},
        {"pricing_metadata": {"as_of": "2026-08-01"}},
        {"pricing_metadata": {"source": "OpenRouter pinned endpoint pricing"}},
        {"pricing_metadata": {"source": "unknown"}},
    ],
    ids=["none", "null", "as-of-only", "custom", "unknown"],
)
def test_refresh_keeps_an_owner_price_without_a_catalog_label(metadata):
    refreshed, changes = _refreshed({**_OWNER_PRICE, **metadata})

    assert {key: refreshed.get(key) for key in _OWNER_PRICE} == _OWNER_PRICE
    assert changes == []


def test_refresh_keeps_a_zero_owner_price():
    refreshed, changes = _refreshed(
        {"input_cost_per_million": 0, "output_cost_per_million": 0}
    )

    assert _quoted(refreshed) == (0, 0)
    assert changes == []


def _quoted(model):
    return tuple(model.get(key) for key in _OWN)


@pytest.mark.parametrize(
    "prices",
    [
        {},
        {"input_cost_per_million": 5},
        {"cached_input_cost_per_million": 4.0},
    ],
    ids=["no-price", "input-only", "cached-only"],
)
def test_refresh_still_prices_a_row_without_both_owner_rates(prices):
    refreshed, changes = _refreshed(prices)

    assert _quoted(refreshed) == (1, 2)
    assert len(changes) == 1


_OWNER_TIERS = [
    {
        "up_to_input_tokens": 1000,
        "input_cost_per_million": 5,
        "output_cost_per_million": 10,
    },
    {"input_cost_per_million": 6, "output_cost_per_million": 12},
]


@pytest.mark.parametrize(
    "prices",
    [
        {"pricing_tiers": _OWNER_TIERS},
        {"pricing_tiers": _OWNER_TIERS, "pricing_metadata": None},
        {"pricing_tiers": _OWNER_TIERS, "pricing_metadata": {"as_of": "2026-08-01"}},
        {"pricing_tiers": _OWNER_TIERS, "pricing_metadata": {"source": "custom"}},
        {"pricing_tiers": _OWNER_TIERS, "pricing_metadata": {"source": "unknown"}},
        {
            "input_cost_per_million": 5,
            "pricing_tiers": [{"output_cost_per_million": 10}],
        },
    ],
    ids=["none", "null", "as-of-only", "custom", "unknown", "rate-on-the-row"],
)
def test_refresh_keeps_owner_tiers_that_price_every_size(prices):
    refreshed, changes = _refreshed(prices)

    assert {key: refreshed.get(key) for key in prices} == prices
    assert _quoted(refreshed) == (prices.get("input_cost_per_million"), None)
    assert changes == []


@pytest.mark.parametrize(
    "tiers",
    [
        _OWNER_TIERS[:1],
        [_OWNER_TIERS[0], {"input_cost_per_million": 6}],
        [
            _OWNER_TIERS[0],
            {"input_cost_per_million": 6, "output_cost_per_million": None},
        ],
        [],
    ],
    ids=["limited-last-tier", "missing-rate", "null-rate", "empty"],
)
def test_refresh_replaces_owner_tiers_that_leave_a_size_unpriced(tiers):
    refreshed, changes = _refreshed({"pricing_tiers": tiers})

    assert _quoted(refreshed) == (1, 2)
    assert "pricing_tiers" not in refreshed
    assert len(changes) == 1


@pytest.mark.parametrize(
    "source",
    ["live catalog", "openrouter routed", "official snapshot", "models overlay"],
)
def test_refresh_still_replaces_labelled_tiers(source):
    refreshed, changes = _refreshed(
        {"pricing_tiers": _OWNER_TIERS, "pricing_metadata": {"source": source}}
    )

    assert _quoted(refreshed) == (1, 2)
    assert "pricing_tiers" not in refreshed
    assert len(changes) == 1


@pytest.mark.parametrize(
    "prices",
    [
        {"pricing_metadata": {"source": "live catalog"}},
        {"pricing_metadata": {"source": "openrouter routed"}},
        {"pricing_metadata": {"source": "official snapshot"}},
        {"pricing_metadata": {"source": "models overlay"}},
        {
            "pricing_metadata": {"source": "live catalog"},
            "pricing_tiers": _OWNER_PRICE["pricing_tiers"],
        },
    ],
    ids=["live", "routed", "snapshot", "overlay", "live-with-tiers"],
)
def test_refresh_still_replaces_a_labelled_price(prices):
    refreshed, changes = _refreshed(
        {"input_cost_per_million": 5, "output_cost_per_million": 10, **prices}
    )

    assert _quoted(refreshed) == (1, 2)
    assert len(changes) == 1


def test_stale_custom_source_openrouter_advice_does_not_refresh():
    model = {
        **_routed("openrouter-override", _RATES),
        "pricing_metadata": {"source": "custom", "as_of": _TODAY.isoformat()},
    }

    entry = _coverage(model, date(2026, 10, 1))

    assert entry["status"] == "stale"
    assert entry["remediation"] == (
        "refresh the reviewed user override or set a newer as-of date"
    )


_FAR_OFF_TIERS = [{"input_cost_per_million": 7, "output_cost_per_million": 11}]
_PROXY = "https://proxy.example.com/v1"


def _row(model="gpt-5.5", provider="openai", **fields):
    return {"provider": provider, "model": model, **fields}


@pytest.mark.parametrize(
    "model",
    [
        _row(pricing_tiers=_FAR_OFF_TIERS),
        _row("gpt-4.1", pricing_tiers=_FAR_OFF_TIERS),
        _row(pricing_tiers=[{**_FAR_OFF_TIERS[0], "up_to_input_tokens": 1000}]),
        _row(pricing_tiers=[]),
        _row(pricing_tiers=_FAR_OFF_TIERS, pricing_metadata={"source": "custom"}),
        _row(
            pricing_tiers=_FAR_OFF_TIERS,
            pricing_metadata={"source": "user override"},
        ),
        _row(input_cost_per_million=7),
        _row(cached_input_cost_per_million=7),
        _row("qwen4-max", "qwen", cache_write_input_cost_per_million=7),
        _row(cache_write_input_cost_per_million=7),
        _row("gemini-4-argon", "gemini", cache_write_input_cost_per_million=7),
        _row(base_url=_PROXY, pricing_tiers=_FAR_OFF_TIERS),
        _row(base_url=_PROXY, input_cost_per_million=7),
        _row("gemini-3.5-flash", "gemini", input_cost_per_million=7),
    ],
    ids=[
        "tiers",
        "untiered",
        "limited-last-tier",
        "empty-tiers",
        "custom-source",
        "user-override",
        "input-only",
        "cached-only",
        "write-only",
        "write-only-unlisted",
        "write-only-gemini",
        "base-url-tiers",
        "base-url-input",
        "redirected",
    ],
)
def test_drops_owner_price(model):
    priced = resolve_pricing([model], {"today": _TODAY})["models"][0]

    assert drops_owner_price(model, priced)


@pytest.mark.parametrize(
    "model",
    [
        _row(input_cost_per_million=7, output_cost_per_million=11),
        _row(),
        _row(
            pricing_tiers=_FAR_OFF_TIERS,
            pricing_metadata={"source": "official snapshot"},
        ),
        _row(
            input_cost_per_million=7,
            pricing_metadata={"source": "live catalog"},
        ),
        _row("vendor/model", "openrouter", pricing_tiers=[]),
    ],
    ids=["both-rates", "no-price", "snapshot", "catalog", "replaced"],
)
def test_drops_no_owner_price(model):
    catalog = [_row("vendor/model", "openrouter", **_RATES)]
    priced = resolve_pricing([model], {"today": _TODAY, "catalog": catalog})

    assert not drops_owner_price(model, priced["models"][0])
