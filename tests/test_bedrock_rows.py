"""Bedrock rows: the Ergo price gate and the Region-scoped retirement rows."""

import json
import sys
from datetime import date

import pytest

from llm_preflight import cli, mcp, migrate, pricing, retirements
from llm_preflight.retirements import (
    PUBLIC_RETIREMENTS,
    retirement_report,
    retirement_verdict,
    snapshot_summary,
)

RUNTIME = "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1"
GLOBAL = {"provider": "bedrock", "model": "global.amazon.ergo-1.0", "base_url": RUNTIME}
SONNET_4_5 = "anthropic.claude-sonnet-4-5-20250929-v1:0"
OPUS_4_1 = "anthropic.claude-opus-4-1-20250805-v1:0"
SONNET_3_7 = "anthropic.claude-3-7-sonnet-20250219-v1:0"
HAIKU_3 = "anthropic.claude-3-haiku-20240307-v1:0"
GOV = "https://bedrock-runtime.us-gov-west-1.amazonaws.com/openai/v1"
CA = "https://bedrock-runtime.ca-central-1.amazonaws.com/openai/v1"


def _model(model, base_url=RUNTIME):
    return {"provider": "bedrock", "model": model, "base_url": base_url}


def _verdict(model, today, base_url=RUNTIME, max_age_days=30):
    report = retirement_report([_model(model, base_url)], today, max_age_days)
    (entry,) = report["models"]
    return entry


@pytest.mark.parametrize(
    ("model", "prices"),
    [
        (
            "global.amazon.ergo-1.0",
            (1.0, 3.0, 0.03, 1.25),
        ),
        (
            "us.amazon.ergo-1.0",
            (1.1, 3.3, 0.033, 1.375),
        ),
    ],
)
def test_ergo_global_and_us_profile_prices(model, prices):
    priced = pricing.apply_public_pricing(_model(model))
    assert (
        priced["input_cost_per_million"],
        priced["output_cost_per_million"],
        priced["cached_input_cost_per_million"],
        priced["cache_write_input_cost_per_million"],
    ) == prices
    metadata = priced["pricing_metadata"]
    assert metadata["source"] == "official snapshot"
    assert metadata["source_url"].endswith("model-card-amazon-ergo-1-0.html")


@pytest.mark.parametrize("model", ["amazon.ergo-1.0", "eu.amazon.ergo-1.0"])
def test_ergo_bare_and_eu_profile_price_unknown(model):
    assert pricing.apply_public_pricing(_model(model)) == _model(model)


@pytest.mark.parametrize(
    "url",
    [
        "https://bedrock-runtime.us-east-1.amazonaws.com:8443/openai/v1",
        "https://bedrock-runtime.us-east-1.amazonaws.com.evil.test/openai/v1",
        "https://bedrock-mantle.us-east-1.api.aws/v1",
        "https://bedrock-runtime-fips.us-east-1.amazonaws.com/openai/v1",
        "https://gateway.example.com/openai/v1",
        "http://bedrock-runtime.us-east-1.amazonaws.com/openai/v1",
    ],
)
def test_ergo_price_unknown_off_a_bedrock_runtime_host(url):
    priced = pricing.apply_public_pricing({**GLOBAL, "base_url": url})
    assert "input_cost_per_million" not in priced
    assert priced["pricing_metadata"]["source"] == "unknown"


def test_bedrock_price_without_base_url_is_unknown():
    model = {"provider": "bedrock", "model": "global.amazon.ergo-1.0"}
    priced = pricing.apply_public_pricing(model)
    assert priced["pricing_metadata"]["source"] == "unknown"


def test_openai_compatible_on_bedrock_host_gets_no_bundled_price():
    model = {**GLOBAL, "provider": "openai_compatible"}
    assert pricing.apply_public_pricing(model) == model


def test_dry_run_refuses_unknown_price_under_a_cost_cap(monkeypatch, tmp_path, capsys):
    config = {
        "prompt": "hi",
        "models": [_model("eu.amazon.ergo-1.0")],
        "max_estimated_cost_usd": 0.5,
        "max_requests": 1,
    }
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config))
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(path), "--dry-run", "--json"]
    )
    with pytest.raises(SystemExit) as caught:
        cli.main()
    assert caught.value.code == 2
    assert "pricing is unknown" in capsys.readouterr().out


def test_ergo_example_dry_run_prices_the_request(
    monkeypatch, capsys, snapshot_review_day
):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "examples/bedrock-amazon-ergo-1.0.json",
            "--pricing-check",
            "--json",
            "--no-save",
            "--no-env-file",
        ],
    )
    cli.main()
    (model,) = json.loads(capsys.readouterr().out)["models"]
    assert model["status"] == "priced"


def test_sonnet_4_5_retiring_on_bedrock_while_anthropic_row_is_retired():
    today = date(2026, 12, 2)
    bedrock = _verdict(SONNET_4_5, today)
    assert bedrock["status"] == "retiring"
    assert bedrock["retirement_date"] == "2027-04-08"
    first_party = retirement_verdict("anthropic", "claude-sonnet-4-5-20250929", today)
    assert first_party["status"] == "retired"
    assert first_party["decision"] == "fail"


@pytest.mark.parametrize(
    "prefix", ["us.", "global.", "eu.", "apac.", "us-gov.", "jp.", "au.", "ca."]
)
def test_profile_prefix_maps_to_base_row(prefix):
    verdict = _verdict(prefix + SONNET_4_5, date(2026, 12, 2))
    assert verdict["status"] == "retiring"
    assert verdict["retirement_date"] == "2027-04-08"


def test_region_selects_group():
    today = date(2026, 12, 2)
    assert _verdict(SONNET_4_5, today)["retirement_date"] == "2027-04-08"
    assert _verdict(SONNET_4_5, today, GOV)["retirement_date"] == "2027-04-27"
    assert _verdict(HAIKU_3, today, CA)["retirement_date"] == "2026-11-27"
    haiku_east = _verdict(HAIKU_3, today)
    assert haiku_east["status"] == "retired"
    assert haiku_east["retirement_date"] == "2026-09-10"


def test_unlisted_region_is_unknown():
    verdict = _verdict(SONNET_3_7, date(2026, 12, 2))
    assert verdict["status"] == "unknown" and verdict["decision"] == "none"
    assert "ap-south-1" in verdict["next_step"]
    assert "eu-west-2" in verdict["next_step"]


def test_no_region_is_unknown():
    verdict = retirement_verdict("bedrock", SONNET_4_5, date(2026, 12, 2))
    assert verdict["status"] == "unknown" and verdict["decision"] == "none"
    other = _verdict(SONNET_4_5, date(2026, 12, 2), "https://x.test/openai/v1")
    assert other["status"] == "unknown"


def test_opus_4_1_turns_retired_on_eol_day():
    before = _verdict(OPUS_4_1, date(2027, 1, 7), max_age_days=90)
    assert (before["status"], before["decision"]) == ("retiring", "inconclusive")
    after = _verdict(OPUS_4_1, date(2027, 1, 8), max_age_days=90)
    assert (after["status"], after["decision"]) == ("retired", "fail")


def test_bedrock_rows_have_no_replacement():
    verdict = _verdict(SONNET_4_5, date(2026, 12, 2))
    assert "replacement" not in verdict and "next_command" not in verdict
    assert "no single replacement recorded" in verdict["next_step"]


def test_ergo_active_row_passes_then_goes_stale():
    ergo = "amazon.ergo-1.0"
    assert _verdict(ergo, date(2026, 12, 2))["status"] == "active"
    assert _verdict(ergo, date(2026, 12, 2))["decision"] == "pass"
    assert _verdict("global." + ergo, date(2026, 12, 2))["status"] == "active"
    assert _verdict(ergo, date(2027, 2, 1))["status"] == "stale"


def test_every_bedrock_row_names_the_aws_source():
    rows = {k: v for k, v in PUBLIC_RETIREMENTS.items() if k[0] == "bedrock"}
    assert len(rows) == 10
    assert all(
        r["source_url"].startswith("https://docs.aws.amazon.com/")
        for r in rows.values()
    )


def test_snapshot_summary_lists_bedrock():
    summary = snapshot_summary()
    assert "bedrock" in summary["providers"]
    assert summary["rows"] == len(PUBLIC_RETIREMENTS)


@pytest.mark.parametrize(
    ("model", "counts"),
    [
        (SONNET_4_5, [31, 2]),
        ("anthropic.claude-opus-4-5-20251101-v1:0", [33]),
        (OPUS_4_1, [3]),
        ("anthropic.claude-sonnet-4-20250514-v1:0", [23]),
        (HAIKU_3, [11, 5, 1]),
    ],
)
def test_region_groups_match_the_lifecycle_page(model, counts):
    groups = PUBLIC_RETIREMENTS[("bedrock", model)]["regions"]
    assert [len(g["regions"]) for g in groups] == counts
    listed = [r for g in groups for r in g["regions"]]
    assert len(listed) == len(set(listed))


SONNET_4_US = "us.anthropic.claude-sonnet-4-20250514-v1:0"
MIGRATE_DAY = date(2026, 12, 4)


def _config(tmp_path, *models):
    path = tmp_path / "benchmark.json"
    path.write_text(
        json.dumps({"name": "bench", "prompt": "hi", "models": list(models)}),
        encoding="utf-8",
    )
    return path


def test_migrate_fails_a_retired_bedrock_row_without_replacement(tmp_path):
    report = migrate.build_report(_config(tmp_path, _model(SONNET_4_US)), MIGRATE_DAY)
    (entry,) = report["models"]
    assert (entry["status"], entry["retirement_date"]) == ("retired", "2026-10-14")
    assert entry["outcome"] == "no_named_replacement"
    assert entry["replacement"] is None
    assert entry["source_url"].endswith("model-lifecycle-legacy.html")
    assert report["decision"] == "fail"
    assert report["candidate_config"] is None
    assert report["paid_requests_made"] == 0


@pytest.mark.parametrize(
    ("model", "base_url", "status", "decision"),
    [
        (SONNET_4_5, RUNTIME, "retiring", "inconclusive"),
        ("global.amazon.ergo-1.0", RUNTIME, "active", "pass"),
        (SONNET_3_7, RUNTIME, "unknown", "none"),
        (SONNET_4_US, None, "unknown", "none"),
        (SONNET_4_US, "https://[", "unknown", "none"),
    ],
)
def test_migrate_and_dry_run_agree_on_the_region(
    tmp_path, model, base_url, status, decision
):
    row = {"provider": "bedrock", "model": model}
    if base_url is not None:
        row["base_url"] = base_url
    report = migrate.build_report(_config(tmp_path, row), MIGRATE_DAY)
    (entry,) = report["models"]
    assert (entry["status"], report["decision"]) == (status, decision)
    assert retirement_report([row], MIGRATE_DAY)["decision"] == decision


def test_migrate_ignores_a_malformed_url_on_another_provider(tmp_path):
    row = {"provider": "openai", "model": "unlisted", "base_url": "https://["}
    report = migrate.build_report(_config(tmp_path, row), MIGRATE_DAY)
    assert report["decision"] == "none"


def test_migrate_ci_exits_1_for_a_retired_bedrock_row(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("llm_preflight.retirements.today_utc", lambda: MIGRATE_DAY)
    path = _config(tmp_path, _model(SONNET_4_US))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "migrate", str(path), "--ci"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 1
    assert "retired [no_named_replacement]" in capsys.readouterr().out


def test_mcp_migrate_plan_fails_a_retired_bedrock_row(tmp_path, monkeypatch):
    monkeypatch.setattr(retirements, "today_utc", lambda: MIGRATE_DAY)
    _config(tmp_path, _model(SONNET_4_US))
    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "migrate_plan",
                "arguments": {"config": "benchmark.json"},
            },
        },
        tmp_path,
    )
    report = response["result"]["structuredContent"]
    assert report["decision"] == "fail"
    assert report["models"][0]["outcome"] == "no_named_replacement"
