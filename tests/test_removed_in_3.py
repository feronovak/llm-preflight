"""What 3.0.0 removed, and what has to keep working without it."""

import json
import re
import sys
from datetime import date
from pathlib import Path

import pytest

from llm_preflight import cli, plan, reporting
from llm_preflight.approval import create_approval_receipt
from llm_preflight.client import uncapped_reasoning_settings
from llm_preflight.commands.init import _provider_starter_config
from llm_preflight.pricing import PUBLIC_PRICING

ROOT = Path(__file__).parents[1]
ANCHOR = "docs/reference/cli.md#removed-in-300"
REMOVED_COMMANDS = ["canary", "catalog", "models", "watch-new", "approve-model"]
REMOVED_FLAGS = [
    ["--interactive"],
    ["--approve-to", "approved.json"],
    ["--matrix"],
    ["--changed-since", "catalog.json"],
    ["--init"],
    ["--profiles", "json"],
    ["--fail-fast"],
]
MOCK = {"provider": "mock", "model": "local", "response": "ok"}


def _run(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    code = 0
    try:
        cli.main()
    except SystemExit as exit_:
        code = exit_.code
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.mark.parametrize("arguments", [[], ["run", "benchmark.json", "--help"]])
@pytest.mark.parametrize("command", REMOVED_COMMANDS)
def test_removed_command_points_to_the_migration_notes(
    monkeypatch, tmp_path, capsys, command, arguments
):
    monkeypatch.chdir(tmp_path)

    code, out, err = _run(monkeypatch, capsys, command, *arguments)

    assert (code, out) == (2, "")
    (line,) = err.splitlines()
    assert f"'{command}' was removed in 3.0.0; 2.x keeps it." in line
    assert line.endswith(ANCHOR)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "argv",
    [
        *(["benchmark.json", *flag] for flag in REMOVED_FLAGS),
        ["init", "starter.json", "--interactive"],
        ["gate", "benchmark.json", "--records", ".", "--profiles", "json"],
    ],
    ids=" ".join,
)
def test_removed_flag_is_an_unknown_option(monkeypatch, tmp_path, capsys, argv):
    monkeypatch.chdir(tmp_path)

    code, _, err = _run(monkeypatch, capsys, *argv)

    assert code == 2
    assert "error: unrecognized arguments: --" in err
    assert list(tmp_path.iterdir()) == []


def test_migration_section_lists_every_removed_name():
    page = (ROOT / "docs/reference/cli.md").read_text(encoding="utf-8")
    section = page.split("\n## Removed in 3.0.0\n", 1)[1]
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    # Release prep renames `Unreleased` to the dated 3.0.0 heading.
    heading = r"3\.0\.0\b" if "\n## 3.0.0" in changelog else "Unreleased"
    release = re.split(rf"\n## {heading}.*\n", changelog, maxsplit=1)[1]
    release = release.split("\n## ", 1)[0]
    names = [
        *REMOVED_COMMANDS,
        *(flag[0] for flag in REMOVED_FLAGS),
        "report --format svg",
        "smoke_eligibility",
    ]

    for name in names:
        assert f"`{name}" in section, name
        assert f"`{name}" in release, name


def test_plan_hash_without_eligibility_is_pinned():
    # Holds no eligibility report: only the prompt's digests moved it since.
    built = plan.dry_run_plan(
        {
            "benchmark": "b",
            "prompt": "hi",
            "models": [{"provider": "mock", "model": "local"}],
        },
        today=date(2026, 10, 9),
    )

    receipt = create_approval_receipt(
        built, note="n", expires_at="2099-01-01T00:00:00+00:00"
    )

    assert (
        receipt["plan_sha256"]
        == (
            "b8c88c96b86879c966882ff9965d2b96fa76639e91becb2666545ab9f19bbcaf"  # pragma: allowlist secret
        )
    )


@pytest.mark.parametrize(
    "model",
    [
        {"provider": "typesafe", "model": "jev-latest"},
        {"provider": "openai", "model": "pictures", "catalog_type": "image"},
    ],
    ids=["jev", "image"],
)
def test_dry_run_warns_about_a_model_a_live_run_refuses(model):
    built = plan.dry_run_plan({"prompt": "hi", "models": [MOCK, model]})

    assert built["configuration_warnings"] == [
        {
            "provider": model["provider"],
            "model": model["model"],
            "message": "not a text model; a live run refuses it",
        }
    ]
    assert "a live run refuses it" in reporting.format_dry_run_plan(built)


def test_catalog_flag_prints_models_without_their_headers(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    headers = {"X-Team": "fixture-header-value"}
    config.write_text(
        json.dumps({"prompt": "hi", "models": [{**MOCK, "headers": headers}]})
    )

    code, out, _ = _run(monkeypatch, capsys, str(config), "--catalog")

    assert code == 0
    (row,) = json.loads(out)
    assert (row["provider"], row["model"]) == ("mock", "local")
    assert "headers" not in row
    assert "fixture-header-value" not in out


def test_mistral_large_4_starter_passes_its_own_budget_check(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "test")

    starter = _provider_starter_config(
        "mistral", "mistral-large-4-0", "MISTRAL_API_KEY"
    )

    plan.check_budget(starter)


@pytest.mark.parametrize(
    "model, adapter",
    [
        ("gpt-5.6-cyber", "openai_responses"),
        ("gpt-6.2-cyber", "openai_responses"),
        ("gpt-6-cyber", "openai_responses"),
        ("gpt-6.1-sol", None),
    ],
)
def test_responses_only_models_get_the_responses_adapter(model, adapter):
    starter = _provider_starter_config("openai", model, "OPENAI_API_KEY")

    assert starter["models"][0].get("adapter") == adapter
    plan.check_budget(starter)


@pytest.mark.parametrize(
    "provider, adapter",
    [("openai", "openai_responses"), ("openrouter", None)],
)
@pytest.mark.parametrize(
    "model", ["gpt-daybreak-blue-latest", "gpt-daybreak-red-latest"]
)
def test_daybreak_aliases_get_the_responses_adapter(model, provider, adapter):
    # No budget check: the aliases have no bundled price.
    starter = _provider_starter_config(provider, model, "TEST_KEY")

    assert starter["models"][0].get("adapter") == adapter


def test_every_bundled_priced_starter_fits_its_cost_cap():
    over = []
    refused = set()
    for provider, model in PUBLIC_PRICING:
        if provider in {"foundry", "bedrock"}:
            continue
        starter = _provider_starter_config(provider, model, "TEST_KEY")
        budget = plan.estimate_budget(starter)
        assert starter["max_estimated_cost_usd"] == 0.05
        assert starter["max_requests"] == 3
        # Reasoning that xAI cannot cap: the run is refused until the limit goes.
        if uncapped_reasoning_settings(starter["models"][0], starter["request"]):
            assert budget["maximum_estimated_cost_usd"] is None, f"{provider}:{model}"
            refused.add(model)
            continue
        assert budget["maximum_estimated_cost_usd"] is not None, f"{provider}:{model}"
        if budget["maximum_estimated_cost_usd"] > 0.05:
            over.append(f"{provider}:{model}")
        limit = starter["request"]["max_output_tokens"]
        assert limit == 128 or (provider, model) == ("openai", "gpt-6.2-cyber")

    assert over == []
    assert refused == {
        "grok-4.3",
        "grok-4.20-0309-reasoning",
        "grok-4.20-multi-agent-0309",
        "grok-4.5",
        "grok-4.6",
        "grok-4.7",
    }


def test_lowered_starter_limit_is_the_largest_that_fits():
    starter = _provider_starter_config("openai", "gpt-6.2-cyber", "OPENAI_API_KEY")
    plan.check_budget(starter)

    starter["request"]["max_output_tokens"] += 1

    with pytest.raises(ValueError, match="exceeds max_estimated_cost_usd"):
        plan.check_budget(starter)


def test_migration_guide_maps_options_of_retired_commands():
    guide = (ROOT / "docs/reference/cli.md").read_text(encoding="utf-8")
    removed = guide.split("## Removed in 3.0.0")[1]
    options = {
        "canary": "--approval --period-ceiling-usd --period-max-requests --note --expires-at --ledger --start-ledger --fingerprint-out",
        "catalog": "--providers --snapshot --write-config --all-unapproved --select-candidates --test --against --ledger --approved",
        "models": "--from --approved --note",
    }
    for command, flags in options.items():
        row = next(
            line for line in removed.splitlines() if line.startswith(f"| `{command}` ")
        )
        for flag in flags.split():
            assert f"`{flag}`" in row
