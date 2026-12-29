"""Published model changes must reach the CLI's trust and cost decisions."""

import json
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

from llm_preflight import cli
from llm_preflight.pricing import (
    apply_public_pricing,
    estimate_sample_cost,
    pricing_coverage_report,
    resolve_pricing,
)
from llm_preflight.retirements import PUBLIC_RETIREMENTS, retirement_verdict

OPENAI_RETIRING = (
    "gpt-4o",
    "gpt-4o-mini",
    "gpt-4.1",
    "gpt-4.1-mini",
    "gpt-4o-2024-08-06",
    "gpt-4o-2024-11-20",
    "gpt-4o-mini-2024-07-18",
    "gpt-4.1-2025-04-14",
    "gpt-4.1-mini-2025-04-14",
)


@pytest.mark.parametrize("model", OPENAI_RETIRING)
def test_october_openai_snapshots_have_the_published_shutdown_boundary(model):
    before = retirement_verdict("openai", model, date(2026, 10, 14))
    assert before["status"] == "retiring"
    assert before["decision"] == "inconclusive"
    assert before["retirement_date"] == "2027-01-14"
    assert before["replacement"] == "gpt-6-luna"
    assert PUBLIC_RETIREMENTS[("openai", model)]["source_url"] == (
        "https://developers.openai.com/api/docs/deprecations"
    )
    on_shutdown = retirement_verdict("openai", model, date(2027, 1, 14))
    assert on_shutdown["status"] == "retired"
    assert on_shutdown["decision"] == "fail"


def test_older_openai_retirements_keep_their_dates_and_drop_deprecated_replacements():
    assert (
        PUBLIC_RETIREMENTS[("openai", "gpt-4o-2024-05-13")]["retirement_date"]
        == "2026-10-23"
    )
    for model in (
        "gpt-4.5-preview",
        "gpt-4-32k",
        "gpt-4-32k-0314",
        "gpt-4-32k-0613",
        "gpt-4-vision-preview",
        "gpt-4-1106-vision-preview",
    ):
        assert "replacement" not in PUBLIC_RETIREMENTS[("openai", model)]


def test_openai_retirement_reaches_source_audit_ci(monkeypatch, tmp_path, capsys):
    (tmp_path / "app.py").write_text('MODEL = "gpt-4.1-2025-04-14"\n')
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 10, 14))
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "--audit-source", str(tmp_path), "--ci", "--json"],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 3
    report = json.loads(capsys.readouterr().out)
    assert report["decision"] == "inconclusive"
    assert report["references"][0]["retirement"]["replacement"] == "gpt-6-luna"


def test_gemini_stable_alias_is_active_and_reports_its_route():
    model, replacement = "gemini-3.7-flash", "gemini-3.8-flash"
    verdict = retirement_verdict("gemini", model, date(2026, 11, 18))
    assert verdict["status"] == "active"
    assert verdict["decision"] == "pass"
    assert verdict["as_of"] == "2026-12-29"
    assert "retirement_date" not in verdict
    assert "replacement" not in verdict
    assert "next_command" not in verdict
    assert "automatically route" in verdict["reason"]
    assert replacement in verdict["reason"]
    assert "not shutting down" in verdict["reason"]


@pytest.mark.parametrize("day", [date(2026, 12, 29), date(2027, 6, 1)])
def test_gemini_3_5_flash_is_deprecated_without_a_date_and_names_its_route(day):
    verdict = retirement_verdict("gemini", "gemini-3.5-flash", day)
    assert (verdict["status"], verdict["decision"]) == ("retiring", "inconclusive")
    assert verdict["replacement"] == "gemini-3.6-flash"
    assert verdict["replacement_status"] in {"active", "stale"}
    assert verdict["routes_to"] == "gemini-3.6-flash"
    assert "retirement_date" not in verdict
    assert verdict["reason"].startswith(
        "deprecated; no shutdown date listed; "
        "requests automatically route to gemini-3.6-flash"
    )


@pytest.mark.parametrize("model", ["gemini-3.6-flash", "gemini-3.8-flash"])
def test_current_gemini_models_have_reviewed_active_rows(model):
    verdict = retirement_verdict("gemini", model, date(2026, 10, 14))
    assert verdict["status"] == "active"
    assert verdict["decision"] == "pass"
    assert "retirement_date" not in verdict


def test_gemini_4_argon_is_deprecated_until_its_routing_date():
    before = retirement_verdict("gemini", "gemini-4-argon", date(2026, 12, 14))
    assert (before["status"], before["decision"]) == ("retiring", "inconclusive")
    assert before["retirement_date"] == "2026-12-15"
    assert before["replacement"] == "gemini-4-carbon"
    after = retirement_verdict("gemini", "gemini-4-argon", date(2026, 12, 15))
    assert (after["status"], after["decision"]) == ("retired", "fail")


@pytest.mark.parametrize(
    ("model", "decision", "exit_code", "routed"),
    [
        ("gemini-3.5-flash", "inconclusive", 3, True),
        ("gemini-3.7-flash", "pass", 0, True),
        ("gemini-3.1-flash-lite", "inconclusive", 3, False),
    ],
)
def test_gemini_rows_reach_source_audit_ci(
    monkeypatch, tmp_path, capsys, model, decision, exit_code, routed
):
    (tmp_path / "app.py").write_text(f'MODEL = "{model}"\n')
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 11, 4))
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "--audit-source", str(tmp_path), "--ci", "--json"],
    )
    try:
        cli.main()
        status = 0
    except SystemExit as exc:
        status = exc.code
    report = json.loads(capsys.readouterr().out)
    assert (report["decision"], status) == (decision, exit_code)
    reason = report["references"][0]["retirement"]["reason"]
    assert ("automatically route" in reason) == routed


@pytest.mark.parametrize(
    ("day", "decision", "exit_code"),
    [(date(2026, 12, 14), "inconclusive", 3), (date(2026, 12, 15), "fail", 1)],
)
def test_gemini_4_argon_reaches_source_audit_ci_at_its_routing_date(
    monkeypatch, tmp_path, capsys, day, decision, exit_code
):
    (tmp_path / "app.py").write_text('MODEL = "gemini-4-argon"\n')
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: day)
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "--audit-source", str(tmp_path), "--ci", "--json"],
    )
    try:
        cli.main()
        status = 0
    except SystemExit as exc:
        status = exc.code
    report = json.loads(capsys.readouterr().out)
    assert (report["decision"], status) == (decision, exit_code)


def test_current_smoke_examples_choose_direct_gemini_routes():
    for name in ("approved-smoke", "cross-provider-run"):
        config = json.loads((Path("examples") / f"{name}.json").read_text())
        models = [m for m in config["models"] if m.get("provider") == "gemini"]
        assert models and all(m["model"] == "gemini-3.8-flash" for m in models)
        assert all(m.get("name", m["model"]) == "gemini-3.8-flash" for m in models)


def run_ergo_example(monkeypatch, capsys, flag):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "examples/amazon-ergo-1.0-openrouter.json",
            flag,
            "--json",
            "--no-save",
            "--no-env-file",
        ],
    )
    try:
        cli.main()
        status = 0
    except SystemExit as exc:
        status = exc.code
    return status, json.loads(capsys.readouterr().out)


def test_ergo_openrouter_example_passes_offline_checks(monkeypatch, capsys):
    config = json.loads(Path("examples/amazon-ergo-1.0-openrouter.json").read_text())
    assert config["models"] == [{"provider": "openrouter", "model": "amazon/ergo-1.0"}]
    status, contract = run_ergo_example(monkeypatch, capsys, "--contract-check")
    assert (status, contract["ok"]) == (0, True)
    status, plan = run_ergo_example(monkeypatch, capsys, "--dry-run")
    assert status == 0
    assert plan["possible_requests"] == 1


@pytest.mark.parametrize("key", [None, "test-key"])
def test_ergo_openrouter_example_price_is_unknown_with_or_without_a_key(
    monkeypatch, capsys, key
):
    if key:
        monkeypatch.setenv("OPENROUTER_API_KEY", key)
    else:
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    status, report = run_ergo_example(monkeypatch, capsys, "--pricing-check")
    assert status == 1
    (model,) = report["models"]
    assert (model["status"], model["source"]) == ("unknown", "unknown")
    assert model["source"] != "official snapshot"


def pricing_day(monkeypatch, day):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(day.year, day.month, day.day, tzinfo=tz)

    monkeypatch.setattr("llm_preflight.clock.datetime", Clock)


@pytest.mark.parametrize(
    "day", [date(2026, 11, 13), date(2026, 12, 1), date(2027, 1, 1)]
)
def test_gemini_4_hydrogen_pricing_is_flat(monkeypatch, day):
    pricing_day(monkeypatch, day)
    model = apply_public_pricing({"provider": "gemini", "model": "gemini-4-hydrogen"})
    assert model["input_cost_per_million"] == 1.5
    assert model["output_cost_per_million"] == 7.5
    assert model["cached_input_cost_per_million"] == 0.075
    assert "pricing_tiers" not in model


@pytest.mark.parametrize(
    "day", [date(2026, 11, 19), date(2026, 12, 1), date(2027, 1, 1)]
)
def test_gemini_4_neon_pricing_is_flat(monkeypatch, day):
    pricing_day(monkeypatch, day)
    model = apply_public_pricing({"provider": "gemini", "model": "gemini-4-neon"})
    assert model["input_cost_per_million"] == 3.0
    assert model["output_cost_per_million"] == 15.0
    assert model["cached_input_cost_per_million"] == 0.15
    assert "pricing_tiers" not in model


@pytest.mark.parametrize(
    "model_id,as_of",
    [("gemini-4-argon", "2026-12-22"), ("gemini-4-carbon", "2026-12-22")],
)
@pytest.mark.parametrize("day", [date(2026, 11, 30), date(2026, 12, 7)])
def test_gemini_4_pricing_is_flat_at_the_listed_rate(monkeypatch, model_id, as_of, day):
    rates = (4, 20, 0.2)
    pricing_day(monkeypatch, day)
    model = apply_public_pricing({"provider": "gemini", "model": model_id})
    assert (
        tuple(
            model[k]
            for k in (
                "input_cost_per_million",
                "output_cost_per_million",
                "cached_input_cost_per_million",
            )
        )
        == rates
    )
    assert model["pricing_metadata"]["as_of"] == as_of
    assert (
        model["pricing_metadata"]["source_url"]
        == "https://aistudio.google.com/docs/pricing"
    )
    assert estimate_sample_cost(
        {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 100}, model
    ) == pytest.approx((200 * rates[0] + 800 * rates[2] + 100 * rates[1]) / 1_000_000)


@pytest.mark.parametrize("model", ["gemini-3.6-flash", "gemini-3.8-flash"])
@pytest.mark.parametrize(
    "day,rates",
    [
        (date(2026, 12, 31), (0.75, 3.75, 0.075)),
        (date(2027, 1, 1), (1.5, 7.5, 0.15)),
    ],
)
def test_current_flash_routes_switch_introductory_prices(
    monkeypatch, model, day, rates
):
    pricing_day(monkeypatch, day)
    priced = apply_public_pricing({"provider": "gemini", "model": model})
    assert (
        tuple(
            priced[k]
            for k in (
                "input_cost_per_million",
                "output_cost_per_million",
                "cached_input_cost_per_million",
            )
        )
        == rates
    )


@pytest.mark.parametrize("model", ["gemini-3.5-flash", "gemini-3.7-flash"])
@pytest.mark.parametrize("persisted", [False, True])
def test_redirected_gemini_prices_are_unknown_including_persisted_official_rates(
    model, persisted
):
    config = {"provider": "gemini", "model": model}
    if persisted:
        config.update(
            input_cost_per_million=1.5,
            output_cost_per_million=9,
            cached_input_cost_per_million=0.15,
            pricing_metadata={"source": "official snapshot", "as_of": "2026-09-28"},
        )
    resolved = resolve_pricing([config])
    assert (
        pricing_coverage_report(resolved["models"], today=date(2026, 10, 13))["models"][
            0
        ]["status"]
        == "unknown"
    )
    assert (
        estimate_sample_cost(
            {"input_tokens": 1000, "output_tokens": 100}, resolved["models"][0]
        )
        is None
    )
    if persisted:
        assert config["input_cost_per_million"] == 1.5


def test_explicit_reviewed_price_override_for_redirected_gemini_is_preserved():
    config = {
        "provider": "gemini",
        "model": "gemini-3.5-flash",
        "input_cost_per_million": 0.75,
        "output_cost_per_million": 3.75,
        "pricing_metadata": {"source": "user override", "as_of": "2026-10-13"},
    }
    assert apply_public_pricing(config) == config


def test_gemini_4_example_is_a_bounded_fixture_verified_plan(snapshot_review_day):
    from llm_preflight.catalog import resolve_models
    from llm_preflight.client import create_client
    from llm_preflight.config import load_config, validate_config_validations
    from llm_preflight.contracts import check_contract
    from llm_preflight.plan import (
        check_budget,
        estimate_budget,
    )

    config = load_config(Path("examples/gemini-4-carbon.json"))
    models = resolve_models(config)
    assert len(models) == 1 and models[0]["model"] == "gemini-4-carbon"
    assert config["max_requests"] == 1
    assert config["repetitions"] == 1 and config["warmups"] == 0
    assert config["request"]["retry"]["max_attempts"] == 1
    assert config["request"]["max_output_tokens"] == 32768
    assert config["max_estimated_cost_usd"] == 0.66
    assert config["require_current_pricing"] is True
    validate_config_validations(config)
    assert check_contract(config)["ok"] is True
    assert (
        pricing_coverage_report(
            models, today=date(2026, 12, 22), require_current_pricing=True
        )["enforcement_ok"]
        is True
    )
    budget = estimate_budget(config, models)
    assert budget["possible_requests"] == 1
    assert budget["maximum_estimated_cost_usd"] == pytest.approx(0.655968)
    assert check_budget(config)["maximum_estimated_cost_usd"] <= 0.66
    assert create_client(models[0], 10).body(config["prompt"], config["request"])[
        "generationConfig"
    ] == {"maxOutputTokens": 32768, "thinkingConfig": {"thinkingLevel": "LOW"}}


def test_release_freshness_covers_gemini_4_example():
    import runpy

    script = runpy.run_path("scripts/release_freshness.py")
    assert "gemini-4-carbon" in script["EXAMPLES"]


@pytest.mark.parametrize(
    "model_id,input_rate,cache_rate,output_rate",
    [
        ("gpt-5.6-luna", 0.2, 0.02, 1.2),
        ("gpt-5.6-terra", 2, 0.2, 12),
        ("gpt-5.6-sol", 5, 0.5, 30),
        ("gpt-6-astra", 10, 1, 50),
        ("gpt-6-sol", 2, 0.2, 10),
        ("gpt-6-luna", 0.1, 0.01, 0.5),
    ],
)
@pytest.mark.parametrize("total_input", [272000, 272001])
@pytest.mark.parametrize("cache_write", [0, 1000])
def test_published_openai_cache_writes_use_the_full_request_context_boundary(
    model_id, input_rate, cache_rate, output_rate, total_input, cache_write
):
    model = apply_public_pricing({"provider": "openai", "model": model_id})
    sample = {
        "input_tokens": total_input,
        "cached_input_tokens": 10000,
        "cache_write_input_tokens": cache_write,
        "output_tokens": 1000,
    }
    if total_input > 272000:
        input_rate *= 2
        cache_rate *= 2
        output_rate *= 1.5
    write_rate = input_rate * 1.25
    expected = (
        (total_input - 10000 - cache_write) * input_rate
        + 10000 * cache_rate
        + cache_write * write_rate
        + 1000 * output_rate
    ) / 1_000_000
    assert estimate_sample_cost(sample, model) == pytest.approx(expected)
    expected_as_of = (
        "2026-12-19" if model_id in {"gpt-5.6-sol", "gpt-5.6-terra"} else "2026-12-22"
    )
    assert model["pricing_metadata"]["as_of"] == expected_as_of


@pytest.mark.parametrize(
    "model_id,input_rate,output_rate",
    [
        ("gpt-5.6-luna", 0.2, 1.2),
        ("gpt-5.6-terra", 2, 12),
        ("gpt-5.6-sol", 5, 30),
        ("gpt-6-astra", 10, 50),
        ("gpt-6-sol", 2, 10),
        ("gpt-6-luna", 0.1, 0.5),
    ],
)
def test_published_openai_cache_write_budget_includes_premium_and_long_context(
    snapshot_review_day,
    model_id,
    input_rate,
    output_rate,
):
    from llm_preflight.plan import estimate_budget

    model = apply_public_pricing({"provider": "openai", "model": model_id})
    config = {
        # The maximum counts one token per byte, plus 32: one past the tier.
        "prompt": "a" * (272001 - 32),
        "repetitions": 1,
        "warmups": 0,
        "request": {"max_output_tokens": 1000, "retry": {"max_attempts": 1}},
    }
    budget = estimate_budget(config, [model])
    assert budget["maximum_estimated_cost_usd"] == pytest.approx(
        (272001 * input_rate * 2 * 1.25 + 1000 * output_rate * 1.5) / 1_000_000
    )


@pytest.mark.parametrize(
    "model,replacement",
    [("gpt-5.4-nano-2026-03-17", "gpt-6-luna"), ("gpt-5.1-2025-11-13", "gpt-6.2-sol")],
)
def test_october_dated_openai_ids_reach_their_announced_retirement_boundary(
    model, replacement
):
    before = retirement_verdict("openai", model, date(2027, 3, 31))
    # Expired review evidence still carries the published retirement date.
    assert before["status"] == "retiring"
    assert "older than 30 days" in before["reason"]
    assert before["retirement_date"] == "2027-04-01"
    assert before["replacement"] == replacement
    after = retirement_verdict("openai", model, date(2027, 4, 1))
    assert after["status"] == "retired"
    assert after["decision"] == "fail"


def test_current_release_refreshes_every_reviewed_snapshot_row():
    from llm_preflight.pricing import PUBLIC_PRICING

    def priced_on(day):
        return {m for (_, m), rates in PUBLIC_PRICING.items() if rates[2] == day}

    assert {rates[2] for rates in PUBLIC_PRICING.values()} == {
        "2026-12-18",
        "2026-12-19",
        "2026-12-21",
        "2026-12-22",
        "2026-12-23",
        "2026-12-29",
    }
    # The three Kimi K3 rows were re-read on 2026-12-29.
    assert priced_on("2026-12-29") == {
        "kimi-k3.1-pro",
        "kimi-k3.1-pro-highspeed",
        "kimi-k3.2-flash",
    }
    # The post-promotion gpt-5.6 Sol rates and the unchanged Terra rates were
    # read from the official pages on 2026-12-02 and again on 2026-12-19.
    # The Z.ai, DeepSeek and MiniMax rows were re-read from their official
    # pricing pages on the same day, and the Mistral Small 4 and Ministral 3 rows
    # were added from their model pages, and the Bedrock Ergo profile rows from
    # the AWS model card.
    # The rows last reviewed on 2026-12-12 and 2026-12-15 (Meta, Qwen, DeepSeek,
    # MiniMax, five Claude rows and gpt-6.3-astra) were re-read on 2026-12-23.
    assert priced_on("2026-12-23") == {
        "muse-wonder-1.0",
        "muse-spark-1.3",
        "muse-spark-1.2",
        "muse-spark-1.1",
        "muse-ember-1.0",
        "muse-ember-1.1",
        "qwen4-max",
        "qwen3.8-max",
        "qwen3.8-flash",
        "qwen3.7-plus",
        "qwen4-35b-a3b",
        "MiniMax-M3",
        "MiniMax-M3.1-Flash",
        "MiniMax-M4",
        "MiniMax-M4-Highspeed",
        "deepseek-flash",
        "deepseek-v4-flash",
        "deepseek-v4-flash-vision-exp",
        "deepseek-v4-pro",
        "claude-mythos-5",
        "claude-mythos-5-1",
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
        "claude-haiku-4-5-20251001",
        "gpt-6.3-astra",
    }
    assert priced_on("2026-12-19") == {
        "gemini-helium",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "glm-5.4",
        "glm-5.3",
        "glm-5.3-flash",
        "glm-5.3-flashx",
        "mistral-small-4-0-26-03",
        "mistral-small-2603",
        "ministral-3-14b-25-12",
        "ministral-14b-2512",
        "ministral-3-8b-25-12",
        "ministral-8b-2512",
        "ministral-3-3b-25-12",
        "ministral-3b-2512",
        "global.amazon.ergo-1.0",
        "us.amazon.ergo-1.0",
    }
    # Every row last read on 2026-12-07 was read again on 2026-12-22.
    assert len(priced_on("2026-12-22")) == 50
    assert priced_on("2026-12-22") >= {
        "claude-opus-4-8",
        "grok-4.3",
        "grok-4.20-0309-reasoning",
        "grok-4.20-0309-non-reasoning",
        "grok-4.20-multi-agent-0309",
        "grok-4.5",
        "grok-4.6",
        "grok-4.7",
        "claude-opus-4-5-20251101",
        "claude-opus-4-6",
        "claude-opus-4-7",
        "claude-sonnet-4-6",
        "gemini-4-neon",
        "gpt-6.2-astra",
        "gpt-6.2-sol",
    }
    assert priced_on("2026-12-21") == {
        "gpt-6-cyber",
        "command-r-plus-08-2024",
        "command-r-03-2024",
        "command-r",
        "command-r-plus-04-2024",
        "command-r-plus",
        "command-light",
    }
    assert priced_on("2026-12-22") >= {
        "claude-opus-5-6",
        "claude-sonnet-5-6",
        "gpt-6.2-cyber",
    }
    assert {row["as_of"] for row in PUBLIC_RETIREMENTS.values()} == {
        "2026-12-15",
        "2026-12-16",
        "2026-12-18",
        "2026-12-19",
        "2026-12-21",
        "2026-12-22",
        "2026-12-23",
        "2026-12-29",
    }

    def retired_on(day):
        return {
            model
            for (_, model), row in PUBLIC_RETIREMENTS.items()
            if row["as_of"] == day
        }

    assert retired_on("2026-12-18") == {"mai-thinking-1"}
    assert "mai-thinking-1" not in retired_on("2026-12-22")
    assert retired_on("2026-12-21") == {"gemini-4-argon"}
    assert len(retired_on("2026-12-22")) == 107
    assert retired_on("2026-12-22") >= {
        "claude-opus-5-6",
        "claude-sonnet-5-6",
        "claude-opus-4-5-20251101",
        "claude-sonnet-4-5-20250929",
    }
    assert retired_on("2026-12-15") == {
        "muse-spark-1.3-contributor",
        "muse-spark-1.2-contributor",
    }
    assert retired_on("2026-12-16") == {
        "gpt-5",
        "gpt-5-mini",
        "gpt-5-nano",
        "gpt-5-pro",
        "o3",
        "o3-pro",
        "gpt-5-2025-08-07",
        "gpt-5-mini-2025-08-07",
        "gpt-5-nano-2025-08-07",
        "gpt-5-pro-2025-10-06",
        "o3-2025-04-16",
        "o3-pro-2025-06-10",
    }
    assert retired_on("2026-12-23") == {
        "minimax-m2.5",
        "minimax-m2.5-highspeed",
        "minimax-m2.7",
        "minimax-m2.7-highspeed",
        "minimax-m2.1",
        "minimax-m2.1-highspeed",
        "minimax-m2",
        "m2-her",
    } | {
        model
        for (provider, model), row in PUBLIC_RETIREMENTS.items()
        if provider in {"mistral", "bedrock"} and row["status"] == "retired"
    }
    # The rows that cite the Gemini deprecations page were re-read on 2026-12-29,
    # and the two Daybreak alias pages were read the same day.
    assert retired_on("2026-12-29") == {
        model
        for (provider, model), row in PUBLIC_RETIREMENTS.items()
        if provider == "gemini" and model != "gemini-4-argon"
    } | {"gpt-daybreak-blue-latest", "gpt-daybreak-red-latest"}
    # The rows still scheduled to retire (or active) were re-read on 2026-12-19.
    assert retired_on("2026-12-19") == {
        "gpt-5.3-codex",
        "gpt-5.1",
        "gpt-5.1-2025-11-13",
        "amazon.ergo-1.0",
        "codestral-2508",
        "mistral-large-2512",
        "mistral-medium-3-5",
        "anthropic.claude-sonnet-4-5-20250929-v1:0",
        "anthropic.claude-opus-4-5-20251101-v1:0",
        "anthropic.claude-opus-4-1-20250805-v1:0",
        "anthropic.claude-3-7-sonnet-20250219-v1:0",
        "anthropic.claude-3-5-sonnet-20240620-v1:0",
        "anthropic.claude-3-5-sonnet-20241022-v2:0",
        "anthropic.claude-3-sonnet-20240229-v1:0",
        "anthropic.claude-3-haiku-20240307-v1:0",
    }


def test_openai_image_models_have_no_retirement_rows():
    assert not [m for (p, m) in PUBLIC_RETIREMENTS if p == "openai" and "image" in m]


def test_current_typesafe_catalog_snapshot_is_priced_but_not_text_callable():
    from llm_preflight.catalog import classify_catalog_model
    from llm_preflight.client import create_client

    model = classify_catalog_model(
        apply_public_pricing({"provider": "typesafe", "model": "jev-1.14.0"})
    )
    assert model["input_cost_per_million"] == 0.042
    assert model["output_cost_per_million"] == 0
    assert model["catalog_type"] == "decision"
    with pytest.raises(ValueError, match="incompatible"):
        create_client(model, 10)
