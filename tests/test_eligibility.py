import json
from pathlib import Path

from llm_preflight.catalog import resolve_models
from llm_preflight.eligibility import smoke_eligibility_report


def test_smoke_eligibility_explains_every_catalog_and_pricing_outcome(
    august_catalog_review,
):
    report = smoke_eligibility_report(
        [
            {
                "provider": "openai",
                "model": "ready",
                "catalog_type": "text-ready",
                "capabilities": {"adapter": "openai_responses"},
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {"as_of": "2026-08-31"},
            },
            {
                "provider": "openai",
                "model": "probe",
                "catalog_type": "text-candidate",
                "capabilities": {"adapter": "openai_responses"},
            },
            {"provider": "openai", "model": "image", "catalog_type": "image"},
            {
                "provider": "openai",
                "model": "unpriced",
                "catalog_type": "text-ready",
                "capabilities": {"adapter": "openai_responses"},
            },
            {
                "provider": "openai",
                "model": "adapter-missing",
                "catalog_type": "text-ready",
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {"as_of": "2026-08-31"},
            },
            {"provider": "openai", "model": "catalog-unknown"},
            {
                "provider": "openai",
                "model": "undated",
                "catalog_type": "text-ready",
                "capabilities": {"adapter": "openai_responses"},
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {"source": "user override"},
            },
            {
                "provider": "openai",
                "model": "stale",
                "catalog_type": "text-ready",
                "capabilities": {"adapter": "openai_responses"},
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {
                    "source": "official snapshot",
                    "as_of": "2020-01-01",
                },
            },
        ],
        {"max_requests": 8, "max_estimated_cost_usd": 1},
    )

    assert report["summary"] == {"discovered": 8, "needs_review": 7, "eligible": 1}
    assert [entry["reason"] for entry in report["models"]] == [
        "eligible",
        "probe_required",
        "incompatible_catalog_type",
        "unknown_pricing",
        "adapter_evidence_required",
        "catalog_evidence_required",
        "undated_pricing",
        "stale_pricing",
    ]


def test_jev_decision_models_are_incompatible_with_text_smoke():
    report = smoke_eligibility_report(
        [
            {
                "provider": "typesafe",
                "model": "jev-latest",
                "catalog_type": "decision",
                "input_cost_per_million": 0.042,
                "output_cost_per_million": 0.0,
                "pricing_metadata": {"as_of": "2026-09-20"},
            }
        ],
        {"max_requests": 8, "max_estimated_cost_usd": 1},
    )

    assert report["models"][0]["eligible"] is False
    assert report["models"][0]["reason"] == "incompatible_catalog_type"


def test_smoke_eligibility_requires_bounded_limits_after_other_evidence(
    august_catalog_review,
):
    report = smoke_eligibility_report(
        [
            {
                "provider": "openai",
                "model": "ready",
                "catalog_type": "text-ready",
                "capabilities": {"adapter": "openai_responses"},
                "input_cost_per_million": 1,
                "output_cost_per_million": 2,
                "pricing_metadata": {"as_of": "2026-08-31"},
            }
        ],
        {"max_requests": 1},
    )

    assert report["models"][0]["reason"] == "bounded_limits_required"


def test_tracked_approved_smoke_cohort_is_fully_eligible(snapshot_review_day):
    config = json.loads(Path("examples/approved-smoke.json").read_text())

    report = smoke_eligibility_report(resolve_models(config), config)

    assert report["summary"] == {"discovered": 6, "needs_review": 0, "eligible": 6}


def test_every_non_eligible_reason_has_a_next_step():
    from llm_preflight.eligibility import ELIGIBILITY_NEXT_STEPS

    report = smoke_eligibility_report(
        [
            {"provider": "openai", "model": "hand-declared"},
            {"provider": "openai", "model": "probe", "catalog_type": "text-candidate"},
            {"provider": "openai", "model": "image", "catalog_type": "image"},
            {"provider": "openai", "model": "no-adapter", "catalog_type": "text-ready"},
            {
                "provider": "openai",
                "model": "unpriced",
                "catalog_type": "text-ready",
                "capabilities": {"adapter": "openai_responses"},
            },
        ],
        {},
    )

    for entry in report["models"]:
        assert entry["eligible"] is False
        assert entry["reason"] in ELIGIBILITY_NEXT_STEPS, entry["reason"]
    assert set(ELIGIBILITY_NEXT_STEPS) >= {
        "probe_required",
        "catalog_evidence_required",
        "incompatible_catalog_type",
        "adapter_evidence_required",
        "unknown_pricing",
        "undated_pricing",
        "stale_pricing",
        "bounded_limits_required",
    }
    assert "eligible" not in ELIGIBILITY_NEXT_STEPS


def test_eligibility_next_step_covers_refused_text_and_priced_entries():
    from llm_preflight.eligibility import eligibility_next_step

    refused = "a live run refuses this model; remove it from the plan"
    assert (
        eligibility_next_step(
            {
                "provider": "typesafe",
                "model": "router",
                "catalog_type": "unknown",
                "reason": "catalog_evidence_required",
            }
        )
        == refused
    )
    assert (
        eligibility_next_step(
            {
                "provider": "mock",
                "model": "jev-2",
                "catalog_type": "text-chat",
                "reason": "incompatible_catalog_type",
            }
        )
        == refused
    )
    text_chat = eligibility_next_step(
        {
            "provider": "openai",
            "model": "chat",
            "catalog_type": "text-chat",
            "reason": "incompatible_catalog_type",
        }
    )
    assert text_chat == (
        "text output without text-ready evidence; `catalog prepare` will not "
        "write it; a reviewed bounded run accepts it"
    )
    image = eligibility_next_step(
        {
            "provider": "openai",
            "model": "img",
            "catalog_type": "image",
            "reason": "incompatible_catalog_type",
        }
    )
    assert "a live run refuses this catalogue type" in image
    assert eligibility_next_step(
        {"provider": "openai", "model": "m", "reason": "unknown_pricing"}
    ) == ("add reviewed direct-provider pricing with an as_of date")


def test_smoke_eligibility_today_decides_pricing_staleness():
    from datetime import date

    row = {
        "provider": "openai",
        "model": "ready",
        "catalog_type": "text-ready",
        "capabilities": {"adapter": "openai_responses"},
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
        "pricing_metadata": {"source": "official snapshot", "as_of": "2026-11-18"},
    }
    config = {"max_requests": 8, "max_estimated_cost_usd": 1}

    fresh = smoke_eligibility_report([row], config, today=date(2026, 11, 30))
    stale = smoke_eligibility_report([row], config, today=date(2027, 3, 1))

    assert fresh["models"][0]["reason"] == "eligible"
    assert stale["models"][0]["reason"] != "eligible"


def test_status_is_per_entry_for_shared_model(august_catalog_review):
    base = {
        "provider": "openai",
        "model": "ready",
        "catalog_type": "text-ready",
        "capabilities": {"adapter": "openai_responses"},
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
    }
    report = smoke_eligibility_report(
        [
            {**base, "name": "priced", "pricing_metadata": {"as_of": "2026-08-31"}},
            {**base, "name": "undated"},
        ],
        {"max_requests": 1, "max_estimated_cost_usd": 1},
    )

    assert [entry["reason"] for entry in report["models"]] == [
        "eligible",
        "undated_pricing",
    ]


def test_entries_carry_the_entry_name():
    report = smoke_eligibility_report(
        [{"provider": "mock", "model": "m", "name": "route-a"}], {}
    )

    assert report["models"][0]["name"] == "route-a"
