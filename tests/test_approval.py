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
from llm_preflight.config import apply_provider_presets, select_custom_prompt
from llm_preflight.plan import dry_run_plan
from llm_preflight.runner import run_benchmark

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


def _prompts_config(own=None, *, priced=True, capped=False, **extra):
    model = {
        "provider": "openai_compatible",
        "model": "priced-model",
        "base_url": "https://llm.example.test/v1",
    }
    if priced:
        model.update(input_cost_per_million=1.25, output_cost_per_million=10.0)
    config = {
        "prompts": [{"name": "review", "prompt": "Reply with ok.", **(own or {})}],
        "profiles": ["review"],
        "request": {"max_output_tokens": 120},
        "models": [model],
        **extra,
    }
    if capped:
        config["max_estimated_cost_usd"] = 100
    return config


def _prompts_verdict(before, after):
    receipt = create_approval_receipt(
        dry_run_plan(before, today=NOW.date()),
        note="Reviewed.",
        expires_at="2099-01-01T00:00:00+00:00",
        now=NOW,
    )
    plan = dry_run_plan(after, today=NOW.date())
    return verify_approval_receipt(receipt, plan, now=NOW)["state"]


def _seed(value):
    return {"request": {"provider_options": {"openai_compatible": {"seed": value}}}}


OWN_SETTING_CHANGES = {
    "temperature": (
        {"request": {"temperature": 0}},
        {"request": {"temperature": 0.5}},
    ),
    "provider_options": (_seed(1), _seed(2)),
    "presets": ({"presets": ["json"]}, {"presets": ["no-reasoning"]}),
    "system_prompt": (
        {"system_prompt": "Be terse."},
        {"system_prompt": "Be blunt."},
    ),
}


@pytest.mark.parametrize("capped", [False, True], ids=["uncapped", "capped"])
@pytest.mark.parametrize("priced", [False, True], ids=["unknown", "known"])
@pytest.mark.parametrize("setting", OWN_SETTING_CHANGES)
def test_receipt_mismatches_when_a_prompts_own_setting_changes(setting, priced, capped):
    before, after = (
        _prompts_config(own, priced=priced, capped=capped)
        for own in OWN_SETTING_CHANGES[setting]
    )

    assert _prompts_verdict(before, after) == "mismatch"


@pytest.mark.parametrize(
    "own",
    [
        {"request": {"temperature": 0}},
        {"presets": ["no-reasoning"]},
        {"system_prompt": "Be terse."},
    ],
    ids=["request", "presets", "system_prompt"],
)
def test_receipt_mismatches_when_a_prompt_gains_or_loses_its_first_own_setting(own):
    plain, set_ = (_prompts_config(value, priced=False) for value in (None, own))

    assert _prompts_verdict(plain, set_) == "mismatch"
    assert _prompts_verdict(set_, plain) == "mismatch"


def _schema_property(kind):
    schema = {"type": "object", "properties": {"_id": {"type": kind}}}
    response_format = {"type": "json_schema", "json_schema": {"schema": schema}}
    return {"request": {"provider_options": {"response_format": response_format}}}


def _in_section(value):
    return {"request": {"provider_options": {"all": {"metadata": {"_id": value}}}}}


@pytest.mark.parametrize(
    "owns",
    [
        # Types of equal length, so the cost cannot show the change.
        (_schema_property("string"), _schema_property("number")),
        (_in_section("a"), _in_section("b")),
        tuple(
            {"system_prompt": [{"type": "text", "text": "Hi.", "_id": value}]}
            for value in ("a", "b")
        ),
    ],
    ids=["schema_property", "provider_section", "system_prompt_block"],
)
def test_receipt_mismatches_when_a_sent_underscore_key_changes(owns):
    before, after = (_prompts_config(own) for own in owns)

    assert _prompts_verdict(before, after) == "mismatch"


@pytest.mark.parametrize(
    "request_with",
    [
        lambda note: {"temperature": 0, "_note": note},
        lambda note: {"retry": {"max_attempts": 2, "_note": note}},
        lambda note: {"provider_options": {"all": {"seed": 1}, "_note": note}},
    ],
    ids=["request", "retry", "beside_sections"],
)
def test_a_note_in_a_prompts_request_keeps_the_receipt(request_with):
    before, after = (
        _prompts_config({"request": request_with(note)}) for note in ("first", "second")
    )

    assert _prompts_verdict(before, after) == "recorded"


def test_a_prompt_that_gains_a_request_of_only_notes_keeps_the_receipt():
    noted = _prompts_config({"request": {"_note": "x"}})

    assert _prompts_verdict(_prompts_config(), noted) == "recorded"


def _unbound_configs():
    own = {"request": {"temperature": 0.5}}
    unselected = _prompts_config()
    unselected["prompts"].append({"name": "other", "prompt": "Hi.", **own})
    top_level = _prompts_config(own, prompt="Reply with ok.")
    del top_level["profiles"]
    selected = _prompts_config(own)
    del selected["profiles"]
    return {
        "no_own_settings": _prompts_config(),
        "built_in_tests": _prompts_config(own, profiles=["support-classification"]),
        "unselected_prompt": unselected,
        "top_level_prompt": top_level,
        "prompt_option": select_custom_prompt(selected, "review"),
    }


UNBOUND_PLAN_HASHES = {
    "no_own_settings": "c07aef6b91fe09a66a2aeaa2a47ecbcc164128f2981e7d1c31e86f83751946bd",  # pragma: allowlist secret
    "built_in_tests": "fd12f72a76f509272ead4938edb70565ff655efe7e9813f8054cf2f908b03416",  # pragma: allowlist secret
    "unselected_prompt": "c07aef6b91fe09a66a2aeaa2a47ecbcc164128f2981e7d1c31e86f83751946bd",  # pragma: allowlist secret
    "top_level_prompt": "6db233fc778cffb47674190337488bd31c8623df840ebc26419e154712a48d41",  # pragma: allowlist secret
    "prompt_option": "cfb461716742b109ef847bd067045a5762fd97bd9551d265c91a2d65054d587a",  # pragma: allowlist secret
}


@pytest.mark.parametrize("case", UNBOUND_PLAN_HASHES)
def test_plan_hash_is_unchanged_without_own_prompt_settings(case):
    plan = dry_run_plan(_unbound_configs()[case], today=NOW.date())

    assert plan_sha256(plan) == UNBOUND_PLAN_HASHES[case]


@pytest.mark.parametrize("presets", [[], ["json"]], ids=["no-presets", "presets"])
def test_plan_request_sha256_equals_the_runs_provenance(presets):
    own = {"request": {"temperature": 0.5}, "system_prompt": "Be terse."}
    config = apply_provider_presets(
        _prompts_config(
            own,
            presets=presets,
            models=[{"provider": "mock", "model": "local", "response": "ok"}],
        )
    )

    (row,) = dry_run_plan(config, today=NOW.date())["test_breakdown"]
    (sent,) = run_benchmark(config)["provenance"]["prompts"]

    assert row["request_sha256"] == sent["request_sha256"]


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
