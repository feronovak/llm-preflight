import json
from datetime import datetime, timezone

import pytest

from llm_preflight import retirement_pr
from llm_preflight.approval import (
    create_approval_receipt,
    load_approval_receipt,
    plan_sha256,
    verify_approval_receipt,
    write_approval_receipt,
)
from llm_preflight.plan import dry_run_plan

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
PLAN = {"benchmark": "b", "possible_requests": 4, "maximum_estimated_cost_usd": 0.1}
FINGERPRINTS = {
    "contract_sha256": "c" * 64,
    "routes_sha256": "r" * 64,
    "selection_sha256": "s" * 64,
}
V1_PLAN_SHA256 = "14e582d088cd3ed97e56a7b9eb576747dc010546a7d8f53302936b64947d31b2"  # pragma: allowlist secret


def v1_receipt():
    return create_approval_receipt(
        PLAN, note="Reviewed.", expires_at="2099-01-01T00:00:00+00:00", now=NOW
    )


def test_existing_v1_receipt_bytes_and_verify_unchanged(tmp_path):
    receipt = v1_receipt()
    assert receipt == {
        "schema_version": 1,
        "kind": "llm-preflight-approval-receipt",
        "created_at": "2026-11-30T12:00:00+00:00",
        "expires_at": "2099-01-01T00:00:00+00:00",
        "note": "Reviewed.",
        "plan_sha256": V1_PLAN_SHA256,
        "bounds": {"possible_requests": 4, "maximum_estimated_cost_usd": 0.1},
        "recorded_human_approval": True,
        "authorizes_paid_run": False,
    }
    path = tmp_path / "v1.json"
    write_approval_receipt(path, receipt, replace=False)
    assert path.read_text() == json.dumps(receipt, indent=2) + "\n"
    assert verify_approval_receipt(receipt, PLAN, now=NOW) == {
        "ok": True,
        "state": "recorded",
        "reason": "receipt matches the current no-spend plan and has not expired",
        "authorizes_paid_run": False,
    }
    changed = verify_approval_receipt(receipt, {**PLAN, "benchmark": "x"}, now=NOW)
    assert changed["state"] == "mismatch"


EDGE_TIMESTAMPS = ["9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00"]


@pytest.mark.parametrize("value", EDGE_TIMESTAMPS)
def test_verify_approval_receipt_reads_an_unconvertible_expiry_as_invalid(value):
    receipt = {**v1_receipt(), "expires_at": value}

    assert verify_approval_receipt(receipt, PLAN, now=NOW)["state"] == "invalid"


def test_a_symlinked_approval_receipt_is_not_read(tmp_path):
    real = tmp_path / "real.json"
    real.write_text("{}")
    link = tmp_path / "receipt.json"
    link.symlink_to(real)

    with pytest.raises(ValueError, match="must not be a symbolic link"):
        load_approval_receipt(link)


def _plan_sha256(prompt):
    # One warmup, five repetitions and two attempts: totals `sum` rounds
    # differently before Python 3.12.
    config = {
        "prompt": prompt,
        "repetitions": 5,
        "warmups": 1,
        "request": {"max_output_tokens": 120, "retry": {"max_attempts": 2}},
        "models": [
            {
                "provider": "openai_compatible",
                "model": "priced-model",
                "base_url": "https://llm.example.test/v1",
                "input_cost_per_million": 1.25,
                "output_cost_per_million": 10.0,
            }
        ],
    }
    receipt = create_approval_receipt(
        dry_run_plan(config, today=NOW.date()),
        note="Reviewed.",
        expires_at="2099-01-01T00:00:00+00:00",
        now=NOW,
    )
    return receipt["plan_sha256"]


def test_plan_hash_is_the_same_on_every_python():
    recorded = "60e8aa3741726fa66cfefd989287c3803aec97ae1ef0d8e2d768383e6fd790bc"  # pragma: allowlist secret
    assert _plan_sha256("Summarize this ticket in one sentence.") == recorded


def test_plan_hash_with_new_characters_is_the_same_on_every_python():
    recorded = "c1ddccc8000de5acad75af30e15de2cf1a085c6b83013f290b79cbc9cf4045f6"  # pragma: allowlist secret
    assert _plan_sha256("\u0870\U0001e030\u2ffc\U0001fae9" * 8) == recorded


def test_a_plan_with_a_nan_maximum_cost_is_never_approved():
    plan = {**PLAN, "maximum_estimated_cost_usd": float("nan")}
    # The line the plan itself prints, so only the cost bound can refuse it.
    line = retirement_pr._approval_line(plan)

    outcome = retirement_pr.check_approval(
        line.replace("max-usd=NaN", "max-usd=1000000"),
        "maintainer",
        "https://example.test/c/1",
        plan,
    )

    assert outcome == {
        "state": "refused",
        "reason": "the approved bounds do not cover the plan",
    }


def test_receipt_ignores_prompt_sizes():
    def plan(**metadata):
        model = {"pricing_metadata": {"source": "openrouter routed", **metadata}}
        return {**PLAN, "models": [model]}

    receipt = create_approval_receipt(
        plan(), note="Reviewed.", expires_at="2099-01-01T00:00:00+00:00", now=NOW
    )

    verdict = verify_approval_receipt(receipt, plan(prompt_sizes="all"), now=NOW)

    assert verdict["state"] == "recorded"


def test_receipt_is_unchanged_without_a_dearer_write_rate(monkeypatch):
    pricing = {
        "prompt": "0.000001",
        "completion": "0.000002",
        "input_cache_write": "0.000001",
    }
    listing = {"data": [{"id": "openai/long", "pricing": pricing}]}
    monkeypatch.setattr("llm_preflight.catalog._get_json", lambda *a, **k: listing)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    config = {"prompt": "ok", "discovery": [{"provider": "openrouter", "limit": 1}]}

    receipt = create_approval_receipt(
        dry_run_plan(config, today=NOW.date()),
        note="Reviewed.",
        expires_at="2099-01-01T00:00:00+00:00",
        now=NOW,
    )

    # Recorded before write rates were read.
    recorded = "c5fc1c95f2470752ce332fd4b2a68f0a246b29eebe73236a280451942f9aa088"  # pragma: allowlist secret
    assert receipt["plan_sha256"] == recorded


def test_a_receipt_records_the_exposed_plan_hash():
    assert v1_receipt()["plan_sha256"] == plan_sha256(PLAN)


def test_receipt_ignores_the_unknown_cost_reason():
    receipt = create_approval_receipt(
        PLAN, note="Reviewed.", expires_at="2099-01-01T00:00:00+00:00", now=NOW
    )

    verdict = verify_approval_receipt(
        receipt, {**PLAN, "unknown_cost_reason": "because"}, now=NOW
    )

    assert verdict["state"] == "recorded"


@pytest.mark.parametrize(
    "bounds",
    [
        {"possible_requests": 9, "maximum_estimated_cost_usd": 0.1},
        {"possible_requests": 4, "maximum_estimated_cost_usd": 9},
        {},
        None,
        {"possible_requests": 4},
        {"possible_requests": 4, "maximum_estimated_cost_usd": 0.1, "extra": 1},
        "key missing",
    ],
)
def test_verify_reports_mismatch_for_bounds_that_differ_from_the_plan(bounds):
    receipt = {**v1_receipt(), "bounds": bounds}
    if bounds == "key missing":
        del receipt["bounds"]

    assert verify_approval_receipt(receipt, PLAN, now=NOW) == {
        "ok": False,
        "state": "mismatch",
        "reason": "receipt bounds differ from the plan's",
        "authorizes_paid_run": False,
    }


def test_expiry_and_plan_hash_are_reported_before_bounds():
    receipt = {**v1_receipt(), "bounds": {}}
    expired = {**receipt, "expires_at": "2000-01-01T00:00:00+00:00"}

    assert verify_approval_receipt(expired, PLAN, now=NOW)["state"] == "expired"
    changed = verify_approval_receipt(receipt, {**PLAN, "benchmark": "x"}, now=NOW)
    assert changed["reason"] == "receipt does not match the current no-spend plan"
