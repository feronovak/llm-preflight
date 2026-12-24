import ast
import hashlib
import json
import math
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


def test_current_snapshots_doc_lists_every_official_pricing_id():
    from llm_preflight.pricing import PUBLIC_PRICING

    page = (ROOT / "docs/guides/current-snapshots.md").read_text()

    assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in page
    from llm_preflight import __version__

    assert f"Package version: **{__version__}**" in page
    assert "not a ranking" in page
    assert "Gemini 4" in page
    assert "no live Gemini 4 result has been measured" not in page
    assert "16/16" in page and "observed-model-comparison.md" in page
    assert "| `qwen` | `qwen4-max` | 1.50 | 4.50 | 2026-12-23 |" in page
    for model, rates in (
        ("qwen3.8-max", "2.00 | 6.00"),
        ("qwen3.8-flash", "0.15 | 0.47"),
    ):
        assert f"| `qwen` | `{model}` | {rates} | 2026-12-23 |" in page
    assert "Model Studio" in page and "account console" in page
    for (provider, model_id), (_, _, as_of) in PUBLIC_PRICING.items():
        rows = [
            line
            for line in page.splitlines()
            if line.startswith(f"| `{provider}` | `{model_id}` |")
        ]
        assert len(rows) == 1 and rows[0].endswith(f"| {as_of} |"), rows


def test_current_snapshots_review_paragraph_names_every_review_date():
    from datetime import date, timedelta

    from llm_preflight.pricing import PUBLIC_PRICING

    page = (ROOT / "docs/guides/current-snapshots.md").read_text()
    paragraph = " ".join(
        next(p for p in page.split("\n\n") if "were reviewed on" in p).split()
    )
    for day in {as_of for _, _, as_of in PUBLIC_PRICING.values()}:
        stale = date.fromisoformat(day) + timedelta(days=31)
        assert day in paragraph, day
        assert f"stale on {stale.isoformat()}" in paragraph, day


def test_docs_home_and_mcp_guide_are_first_class_entry_points():
    readme = (ROOT / "README.md").read_text()
    mcp_guide = (ROOT / "docs/automation/mcp.md").read_text()

    assert "## MCP for coding agents" in readme
    assert "## Connect common coding agents" in mcp_guide
    assert "### Codex" in mcp_guide
    assert "### Claude Code" in mcp_guide
    assert "### Cursor" in mcp_guide
    assert "## Registry discovery" in mcp_guide
    assert "## Clean-install verification" in mcp_guide
    assert "docs/index.md" in readme
    assert "docs/guides/current-snapshots.md" in readme
    assert (ROOT / "docs/index.md").is_file()
    assert (ROOT / "docs/automation/mcp.md").is_file()


def load_measured_data():
    from scripts.render_measured_models import load_data

    return load_data()


def _all_measured_rows():
    """Every row, a model re-measured later replacing its earlier row."""
    latest = {
        (row["model"], row["route"]): row
        for day in (
            "2026-10-29",
            "2026-11-11-five-models",
            "2026-11-11",
            "2026-11-11-flash-lite",
            "2026-11-13",
            "2026-11-17",
            "2026-11-18",
            "2026-11-18-gpt-6-2-astra",
            "2026-11-18-glm-5.3",
            "2026-11-18-glm-5.3-flashx",
            "2026-11-18-glm-5.3-flash",
            "2026-11-18-kimi-k3.1-pro",
            "2026-11-19",
            "2026-12-04",
            "2026-12-08",
            "2026-12-12",
            "2026-12-19-gemini-helium",
            "2026-12-19-mistral-5-flash",
            "2026-12-19-mistral-5-nano",
            "2026-12-22-claude-opus-5-6",
            "2026-12-22-claude-sonnet-5-6",
        )
        for row in json.loads(
            (ROOT / f"docs/data/model-comparison-{day}.json").read_text()
        )["rows"]
    }
    return list(latest.values())


def _summary_rows():
    return [r for r in _all_measured_rows() if r["model"] != "claude-mythos-5-2"]


def _expected_cells(row):
    """Passed, API errors, latency and cost as the data, not the renderer, gives them."""
    errors = row["requests"] - row["api_successful"]
    rate_limits = sum(f.get("category") == "rate_limit" for f in row["failures"])
    passed = f"{row['valid']}/{row['api_successful']}"
    if row.get("contract_failure_summary"):
        passed += f" · {row['contract_failure_summary']}"
    cost = row["estimated_cost_usd"]
    return [
        passed,
        f"{errors} rate limits" if errors and rate_limits == errors else str(errors),
        f"{row['mean_latency_seconds']:.3f}s",
        f"${cost:.6f}"
        if cost is not None
        else f"${row['known_cost_subtotal_usd']:.6f} known",
    ]


def _svg_cells(path):
    import xml.etree.ElementTree as ET

    ns = {"svg": "http://www.w3.org/2000/svg"}
    image = ET.parse(path).getroot()
    shown = {}
    for group in image.findall("svg:g[@data-model]", ns):
        cells = ["".join(cell.itertext()) for cell in group.findall("svg:text", ns)]
        shown[group.get("data-model")] = cells
    return image, shown


def test_documented_model_list_matches_comparison_evidence():
    rows = _summary_rows()
    readme = (ROOT / "README.md").read_text()
    ns = {"svg": "http://www.w3.org/2000/svg"}
    assert len(rows) == 38
    snapshots = (ROOT / "docs/guides/current-snapshots.md").read_text()
    assert f"measured {len(rows)} models with" in snapshots
    assert f"A {len(rows) + 1}th route, `claude-mythos-5-2`" in snapshots
    for name in (
        "measured-models-2026-11-11.svg",
        "measured-models-2026-11-11-light.svg",
    ):
        assert name in readme
        image, shown = _svg_cells(ROOT / "docs/images" / name)
        assert set(shown) == {row["display_name"] for row in rows}
        for row in rows:
            assert shown[row["display_name"]] == [
                f"{row['display_name']} · {row['route']}",
                *_expected_cells(row),
            ]
        assert "Mythos" not in "".join(image.itertext())
        assert "not a ranking" in image.find("svg:desc", ns).text
        assert not image.findall(".//svg:script", ns)
    section = readme.split("## Observed results", 1)[1].split("\n## ", 1)[0]
    assert "Mythos" not in section
    # The README table repeats every cell for readers that cannot see the image.
    for row in rows:
        passed, errors, latency, cost = _expected_cells(row)
        assert (
            f"| {row['display_name']} | {row['route']} | "
            f"{'Passed 8/8' if row['valid'] == 8 else 'Contract failures' if row['api_successful'] == 8 else 'Incomplete'}"
            f" | {passed} | {errors} | {latency} | {cost} | {row['observed_on']} |"
        ) in readme
    from scripts.render_measured_models import MODEL_ORDER, table_rows

    details = section.split("<details>", 1)[1].split("</details>", 1)[0]
    listed = [
        ln.split("|")[1].strip() for ln in details.splitlines() if ln.startswith("| ")
    ]
    assert listed[1:] == [row["name"] for row in table_rows(load_measured_data())]
    guide = (ROOT / "docs/guides/observed-model-comparison.md").read_text()
    main = guide.split("| Provider route |", 1)[1].split("\n\n", 1)[0]
    ids = [ln.split("`")[1] for ln in main.splitlines() if "`" in ln]
    assert ids == [m for m in MODEL_ORDER if m in ids]
    assert {row["provider"] for row in rows} == {
        "openai",
        "anthropic",
        "gemini",
        "xai",
        "deepseek",
        "qwen",
        "zai",
        "moonshot",
        "minimax",
        "mistral",
    }
    assert all("OpenRouter" not in row["route"] for row in rows)


def test_light_image_is_the_light_theme_render(tmp_path):
    output = tmp_path / "light.svg"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/render_measured_models.py"),
            "--theme",
            "light",
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (
        output.read_bytes()
        == (ROOT / "docs/images/measured-models-2026-11-11-light.svg").read_bytes()
    )


def test_readme_counts_and_alt_text_follow_the_measured_data():
    rows = _summary_rows()
    readme = (ROOT / "README.md").read_text()
    checks = sum(row["requests"] for row in rows)
    passed = sum(row["valid"] for row in rows)
    known = sum(row["known_cost_subtotal_usd"] or 0 for row in rows)
    calls = sum(row["cost_coverage"]["known_requests"] for row in rows)
    full = sum(row["valid"] == row["requests"] for row in rows)
    assert (len(rows), checks, passed, full, calls) == (38, 304, 297, 35, 299)
    assert sum(row["api_failures"] for row in rows) == 5
    assert f"**{passed} of {checks} checks" in readme
    assert f"**{full} models passed all eight\nchecks.**" in readme
    assert f"**${known:.8f}**" in readme
    assert f"across {calls} calls with usage" in readme
    assert "the five error\nresponses" in readme
    assert f"**{len(rows)} native model routes**" in readme
    assert "as of 2026-12-22" in readme
    assert "between 2026-10-29" not in readme and "All 20" not in readme
    assert (
        "38 models attempted on 8 checks: 35 passed 8/8, 2 passed 7/8, "
        "Kimi 3 responses and 5 rate limits"
    ) in readme


def test_the_guide_keeps_the_hidden_row_the_summary_leaves_out():
    guide = (ROOT / "docs/guides/observed-model-comparison.md").read_text()
    assert "`claude-mythos-5-2`" in guide and "HTTP 404" in guide


def test_no_response_group_shows_not_available_not_zero_of_eight(tmp_path):
    source = json.loads(
        (ROOT / "docs/data/model-comparison-2026-11-11-five-models.json").read_text()
    )
    source["rows"] = [r for r in source["rows"] if r["model"] == "claude-mythos-5-2"]
    data = tmp_path / "none.json"
    data.write_text(json.dumps(source))
    output = tmp_path / "none.svg"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/render_measured_models.py"),
            "--data",
            str(data),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    _, shown = _svg_cells(output)
    assert shown["Claude Mythos 5.2"][1:] == ["not available", "8 × HTTP 404", "—", "—"]


def test_historical_comparison_aggregates_keep_the_original_case_contract():
    data = json.loads((ROOT / "docs/data/model-comparison-2026-10-14.json").read_text())
    study = (ROOT / "docs/guides/observed-model-comparison.md").read_text()
    current_method = study.split("## 2026-10-14 bounded comparison", 1)[1].split(
        "## Historical method", 1
    )[0]
    assert "cache-hit rates" in current_method
    assert "or cache discounts" not in current_method
    for row in data["rows"]:
        if row["cached_input_tokens"]:
            assert str(row["cached_input_tokens"]) in current_method
    original = json.loads((ROOT / "examples/anthropic-5.5-comparison.json").read_text())
    case_hash = hashlib.sha256(
        json.dumps(original["prompts"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert data["method"]["case_set_sha256"] == case_hash
    assert data["method"]["case_source"] == "examples/anthropic-5.5-comparison.json"
    assert data["method"]["suite_repetitions"] == 2
    assert data["method"]["warmups"] == 0
    assert data["method"]["concurrency"] == 1
    assert len(data["rows"]) == 12
    assert sum(row["requests"] for row in data["rows"]) == 192
    assert sum(row["configured_cap_usd"] for row in data["rows"]) <= 5.73
    for row in data["rows"]:
        assert row["requests"] == 16
        assert row["retry_count"] == 0
        assert row["api_successful"] + row["api_failures"] == row["requests"]
        assert row["valid"] + row["contract_failures"] == row["api_successful"]
        if row["decision"] == "pass":
            assert row["valid"] == 16 and row["cost_coverage"]["known_requests"] == 16
        assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
        request = row["request"]
        assert request["retry"]["max_attempts"] == 1
        assert request["max_output_tokens"] == (
            32768 if row["model"] == "gemini-4-argon" else 512
        )
        if row["provider"] == "openrouter":
            route = request["provider_options"]["openrouter"]["provider"]
            assert route["allow_fallbacks"] is False
            assert route["only"] == (
                ["alibaba/us-east-1"]
                if row["model"].startswith("qwen/")
                else ["relace"]
            )
    for key in (
        "requests",
        "api_successful",
        "valid",
        "api_failures",
        "contract_failures",
        "retry_count",
    ):
        assert data["totals"][key] == sum(row[key] for row in data["rows"])
    if all(row["estimated_cost_usd"] is not None for row in data["rows"]):
        assert math.isclose(
            data["totals"]["estimated_cost_usd"],
            sum(row["estimated_cost_usd"] for row in data["rows"]),
        )
    else:
        assert data["totals"]["estimated_cost_usd"] is None
    assert math.isclose(
        data["totals"]["known_cost_subtotal_usd"],
        sum(row["known_cost_subtotal_usd"] or 0 for row in data["rows"]),
    )
    for row in data["rows"]:
        if row["api_successful"] == 0:
            assert row["mean_latency_seconds"] is None
            assert row["estimated_cost_usd"] is None
    serialized = json.dumps(data)
    for private_marker in (
        "/home/",
        "scratchpad/",
        '"response":',
        '"user_id":',
        '"api_key":',
    ):
        assert private_marker not in serialized


def test_comparison_reconstruction_preserves_an_existing_config(tmp_path):
    guide = (ROOT / "docs/guides/observed-model-comparison.md").read_text()
    snippet = re.search(r"python3 - <<'PYCODE'\n(.*?)\nPYCODE", guide, re.DOTALL)
    assert snippet is not None
    for relative in (
        "docs/data/model-comparison-2026-10-29.json",
        "examples/current-model-comparison.json",
    ):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / relative).read_bytes())
    generated = subprocess.run(
        [sys.executable, "-c", snippet.group(1)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert generated.returncode == 0, generated.stderr
    config = tmp_path / "comparison.json"
    assert json.loads(config.read_text())["models"] == [
        {"provider": "gemini", "model": "gemini-4-argon"}
    ]
    config.write_text('{"name":"existing application contract"}\n')
    repeated = subprocess.run(
        [sys.executable, "-c", snippet.group(1)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert repeated.returncode != 0
    assert "FileExistsError" in repeated.stderr
    assert json.loads(config.read_text()) == {"name": "existing application contract"}


def test_mcp_release_notes_and_security_boundary_are_current():
    changelog = (ROOT / "CHANGELOG.md").read_text()
    mcp_guide = (ROOT / "docs/automation/mcp.md").read_text()
    feature_map = (ROOT / "docs/FEATURE_MAP.md").read_text()

    for change in (
        "model aliases and provider presets",
        "`ping`",
        "Do not load `.env.production`",
        "mock or unconfirmed runs",
        "`confirm_paid_run`",
    ):
        assert change in changelog
    assert "server requires `confirm_paid_run: true`" in mcp_guide
    assert "agent-supplied boolean" in mcp_guide
    assert "not proof of user approval" in mcp_guide
    assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in feature_map
    assert "current-price coverage gate" in feature_map
    assert "`--doctor` — validate config, keys, model resolution" in feature_map
    assert "Schema-versioned agent decision contract" in feature_map
    assert "Opt-in, versioned agent-instruction block" in feature_map
    assert "Catalog-to-smoke eligibility" in feature_map
    assert "Official pricing snapshots for named public model IDs" in feature_map
    assert "no-spend tool hints and workflow resource" in feature_map
    assert "registry manifest and repository plugin skill" in feature_map
    assert "GPT-5.6 Luna" in changelog
    assert "GPT-5.6 Terra" in changelog
    pricing_guide = (ROOT / "docs/guides/pricing-and-safety.md").read_text()
    assert "## Snapshot verification" in pricing_guide
    assert "source_url" in pricing_guide
    assert "## Release price review" in pricing_guide


def test_mcp_guide_says_validate_config_does_not_evaluate_fixtures():
    guide = " ".join((ROOT / "docs/automation/mcp.md").read_text().split())
    row = guide.split("| `validate_config` |")[1].split("| `dry_run_plan` |")[0]

    assert "does not evaluate `validation_fixtures`" in row
    assert "CLI `--contract-check`" in row
    assert "`run_preflight` refuses a config whose fixtures fail" in row


def test_coding_agents_documents_the_inconclusive_exit_code():
    coding_agents = (ROOT / "docs/automation/coding-agents.md").read_text()

    assert "`3` for inconclusive evidence" in coding_agents


def test_docs_match_the_2_10_0_workflow_and_current_workflow_pin():
    readme = (ROOT / "README.md").read_text()
    ci = (ROOT / "docs/automation/ci.md").read_text()
    workflow = (ROOT / "examples/github-actions/preflight.yml").read_text()
    docmap = (ROOT / "docs/DOCMAP.md").read_text()

    assert "## CLI, CI, and MCP" in readme
    assert "Works as a CLI, GitHub Action, and local MCP server" in readme
    assert (
        "Release notes for every version are in the [changelog]"
        "(https://github.com/feronovak/llm-preflight/blob/main/CHANGELOG.md)." in readme
    )
    model_change = (ROOT / "docs/guides/model-change.md").read_text()
    assert "## Common jobs" in model_change
    assert "docs/guides/model-change.md#common-jobs" in readme
    assert "catalog prepare benchmarks/watch.json" in model_change
    assert "## Safety boundary" in readme
    assert "llm-preflight==2.34.1" in workflow
    assert "starter workflow pins the latest published package, 2.34.1" in ci
    assert (
        "| [`docs/reference/decision.md`](reference/decision.md) | Agent decision contract "
        "| stamped | 2026-12-22 | v2.34.1 |"
    ) in docmap


def test_readme_leads_with_a_safe_first_run_and_workflow_choices():
    readme = (ROOT / "README.md").read_text()

    assert "## Try it in 60 seconds" in readme
    assert "## Choose your path" in readme
    assert "**Configure a coding agent.**" in readme
    assert "llm-preflight-mcp --workspace" in readme
    assert "## Safety boundary" in readme
    assert "## Common jobs" in (ROOT / "docs/guides/model-change.md").read_text()
    assert "docs/guides/model-change.md#common-jobs" in readme
    assert "No preflight, no merge." in readme
    assert "A signed record" not in readme
    assert "The pre-merge check for LLM changes." not in readme
    assert "## CLI, CI, and MCP" in readme
    assert "## Delivered in 2.8.0" not in readme
    assert "## Delivered in 2.7.5" not in readme
    assert readme.index("## Try it in 60 seconds") < readme.index("## First live run")
    assert (
        readme.index("## Try it in 60 seconds")
        < readme.index("## Observed results on a support-routing contract")
        < readme.index("## First live run")
    )
    paths = readme.split("## Choose your path", 1)[1].split("\n## ", 1)[0]
    for destination in (
        "docs/getting-started/project-integration.md",
        "docs/guides/model-change.md",
        "docs/automation/ci.md",
        "docs/automation/mcp.md",
    ):
        assert destination in paths
    assert "Version **2." not in readme
    assert "Version 2." not in readme
    live_section = readme.split("## First live run", 1)[1].split("\n## ", 1)[0]
    assert "llm-preflight init live.json --template provider" in live_section
    assert "cp benchmark.example.json" not in live_section
    assert live_section.index("--pricing-check") < live_section.index("--dry-run")
    assert "six requests per model" in readme
    assert "Version 2." not in readme


def test_readme_commands_need_no_source_checkout():
    readme = (ROOT / "README.md").read_text()
    commands = "\n".join(re.findall(r"```bash\n(.*?)\n```", readme, re.DOTALL))
    assert "python3 -m llm_preflight" not in commands
    assert "examples/" not in commands


def test_readme_provider_starter_has_runnable_local_contract_fixtures(tmp_path):
    config = tmp_path / "live.json"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "llm_preflight",
            "init",
            str(config),
            "--template",
            "provider",
            "--provider",
            "openai",
            "--model",
            "gpt-6.1-sol",
            "--api-key-env",
            "OPENAI_API_KEY",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    data = json.loads(config.read_text())
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "llm_preflight",
            str(config),
            "--contract-check",
            "--no-env-file",
            "--json",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert {f["expect"] for f in data["validation_fixtures"]} == {"pass", "fail"}


def test_marketplace_action_writes_no_spend_and_paid_github_summaries():
    action = (ROOT / "action.yml").read_text()

    assert 'default: "2.34.1"' in action
    assert "GITHUB_STEP_SUMMARY" in action
    assert "No generation requests were made by the default checks." in action
    assert 'python -m llm_preflight report "$result_file" --format markdown' in action
    assert 'result_file="$(mktemp)"' in action
    assert "trap 'rm -f \"$result_file\"' EXIT" in action


def test_cli_and_pricing_docs_cover_every_builtin_pack_and_pricing_gate():
    cli_reference = (ROOT / "docs/reference/cli.md").read_text()
    pricing_guide = (ROOT / "docs/guides/pricing-and-safety.md").read_text()

    for profile in (
        "quick-migration-check",
        "exact-routing-check",
        "structured-output-check",
        "numeric-instruction-check",
        "concurrency-health-check",
        "strict-json-extraction",
        "support-classification",
        "code-patch-summary",
        "source-grounded-quiz",
        "refusal-boundary-check",
    ):
        assert profile in cli_reference
        assert profile in pricing_guide
    assert "`--help`" in cli_reference
    assert "`--version`" in cli_reference
    assert "does not by itself block a benchmark" in cli_reference


def test_agent_honesty_docs_distinguish_terminal_decisions_and_pricing_gates():
    readme = (ROOT / "README.md").read_text()
    coding_agents = (ROOT / "docs/automation/coding-agents.md").read_text()
    agent_validation = (ROOT / "docs/automation/agent-validation.md").read_text()
    decision_reference = (ROOT / "docs/reference/decision.md").read_text()
    agents = (ROOT / "AGENTS.md").read_text()

    assert readme.index("python3 -m pip install llm-preflight") < readme.index(
        "llm-preflight init"
    )
    model_change = (ROOT / "docs/guides/model-change.md").read_text()
    assert "pricing advisory" in model_change
    assert "fail-closed coverage gate" in model_change
    assert "llmci" not in readme
    assert "llm-preflight benchmark.json --pricing-check" in coding_agents
    assert "llm-preflight benchmark.json --pricing-check" in agent_validation
    assert "terminal summary is not the decision object" in decision_reference
    assert "- llm_preflight/decision.py" in agents


def test_visitor_docs_stamp_json_evidence_and_release_scope_are_current():
    for page in (ROOT / "docs/reference/decision.md",):
        assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in page.read_text()

    assert (
        "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1"
        in (ROOT / "docs/automation/ci.md").read_text()
    )

    for page in (ROOT / "docs/guides/model-catalog.md",):
        assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in page.read_text()

    for page in (ROOT / "docs/reference/results.md",):
        assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in page.read_text()

    for page in (ROOT / "docs/automation/change-plans.md",):
        assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in page.read_text()

    coding_agents = (ROOT / "docs/automation/coding-agents.md").read_text()
    assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in coding_agents
    for step in coding_agents.split("## ")[1:]:
        if "Run `--doctor`, `--pricing-check`, and `--dry-run`" in step:
            assert "`retirements` decision" in step

    assert (
        "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1"
        in (ROOT / "docs/reference/cli.md").read_text()
    )

    for page in (ROOT / "docs/automation/mcp.md",):
        assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in page.read_text()

    for page in (ROOT / "docs/reference/configuration.md",):
        assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in page.read_text()

    assert (
        "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1"
        in (ROOT / "docs/guides/pricing-and-safety.md").read_text()
    )

    assert (
        "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1"
        in (ROOT / "docs/index.md").read_text()
    )
    assert (
        "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1"
        in (ROOT / "README.md").read_text()
    )
    assert (
        "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1"
        in (ROOT / "docs/FEATURE_MAP.md").read_text()
    )

    safe_demo = (ROOT / "docs/getting-started/safe-demo.md").read_text()
    assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in safe_demo
    assert "llm-preflight init live.json --template provider --interactive" in safe_demo
    assert safe_demo.count("**Last reviewed:**") == 1
    ci = (ROOT / "docs/automation/ci.md").read_text()

    assert '"state": "inconclusive"' in safe_demo
    assert "saved JSON artifact" in " ".join(safe_demo.split())
    assert "## Release documentation checklist" in ci
    assert "examples/github-actions/preflight.yml" in ci
    assert "tests/test_package.py" in ci


def test_marketplace_action_docs_describe_the_current_published_release():
    action_guide = (ROOT / "docs/automation/github-action.md").read_text()

    assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in action_guide
    assert 'package-version: "2.34.1"' in action_guide
    assert "source defaults to `2.34.1`" in action_guide
    assert "An immutable release tag keeps the default of the release before it" in (
        " ".join(action_guide.split())
    )
    assert "`v2.22.1` release tag retains the `2.22.0`" in action_guide
    assert (
        "it installs the `action.yml` default, which must be a published package"
        in (" ".join(action_guide.split()))
    )
    assert "under development" not in action_guide


def test_project_integration_example_supports_local_contract_and_plan():
    config = ROOT / "examples/project-integration/support-routing.json"
    guide = (ROOT / "docs/getting-started/project-integration.md").read_text()
    copied_config = re.search(r"```json\n(.*?)\n```", guide, re.DOTALL)
    assert copied_config is not None
    assert json.loads(copied_config.group(1)) == json.loads(config.read_text())
    for flag in ("--contract-check", "--dry-run"):
        result = subprocess.run(
            [sys.executable, "-m", "llm_preflight", str(config), flag, "--no-env-file"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr + result.stdout

    readme = (ROOT / "README.md").read_text()
    docs_index = (ROOT / "docs/index.md").read_text()
    assert "docs/getting-started/project-integration.md" in readme
    assert "getting-started/project-integration.md" in docs_index


def test_ci_mock_evidence_step_keeps_one_run_block_indentation():
    ci = (ROOT / "docs/automation/ci.md").read_text()
    step = ci.split("- name: Run the no-key mock evidence job")[1].split("```")[0]
    lines = [line for line in step.split("run: |\n")[1].splitlines() if line.strip()]

    # The first line sets a YAML block's indentation; a shallower line ends it.
    assert {len(line) - len(line.lstrip()) for line in lines} == {4}


def test_change_plans_guide_is_indexed_in_the_generated_document_map():
    docmap = (ROOT / "docs/DOCMAP.md").read_text()

    assert "docs/automation/change-plans.md" in docmap
    assert "docs/guides/current-snapshots.md" in docmap
    assert "docs/guides/reports.md" in docmap


def test_positioning_stays_local_and_decisions_and_reference_stay_public():
    readme = (ROOT / "README.md").read_text()
    index = (ROOT / "docs/index.md").read_text()
    action = (ROOT / "docs/automation/github-action.md").read_text()
    rubric = (ROOT / "docs/development/build-rating.md").read_text()
    when_to_use = (ROOT / "docs/product/when-to-use.md").read_text()
    decisions = (ROOT / "docs/DECISIONS.md").read_text()
    reference = (ROOT / "docs/reference/decision.md").read_text()
    metadata = (ROOT / "pyproject.toml").read_text()
    tracked = set(
        subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True).splitlines()
    )
    gitignore = (ROOT / ".gitignore").read_text()

    assert "## Choose your path" in readme
    assert "docs/guides/model-catalog.md" in readme
    assert "No preflight, no merge." in readme
    assert "A signed record" not in readme
    assert (
        "It doesn't certify production behaviour. It proves the check was done."
        in readme
    )
    assert (
        "Check LLM responses against the output rules your application depends on"
        in readme
    )
    for page in (readme, index, action, rubric, when_to_use):
        assert "NORTH_STAR.md" not in page
        assert "product/positioning.md" not in page
    assert "docs/NORTH_STAR.md" in gitignore
    assert "docs/product/positioning.md" in gitignore
    assert "docs/NORTH_STAR.md" not in tracked
    assert "docs/product/positioning.md" not in tracked
    assert "docs/DECISIONS.md" in tracked
    assert "docs/reference/decision.md" in tracked
    assert "docs/product/when-to-use.md" in tracked
    assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in when_to_use
    assert "../reference/decision.md" in when_to_use
    assert "../reference/decision.md" in action
    assert "schema_version" in reference
    assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in decisions
    for decision in (
        "Local-first execution",
        "Standard-library runtime",
        "Three-state decisions",
        "Human approval for spend and promotion",
        "Typed-decision models stay out of text preflight",
        "Independent, probe-based build ratings",
    ):
        assert decision in decisions
    assert (
        'description = "The pre-merge check for LLM model, prompt, schema, and provider changes"'
        in metadata
    )


def test_project_map_indexes_distribution_assets():
    project_map = (ROOT / "docs/PROJECT_MAP.md").read_text()

    assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in project_map
    assert "CI workflows and safe issue forms" in project_map
    assert "llm_preflight/images.py" in project_map
    assert "action.yml" in project_map
    assert "server.json" in project_map
    assert "plugins/llm-preflight/" in project_map


def test_local_markdown_links_resolve_after_docs_reorganization():
    for page in (ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))):
        for target in re.findall(r"\]\(([^)]+)\)", page.read_text()):
            target = target.split("#", 1)[0]
            if not target or "://" in target:
                continue
            assert (page.parent / target).is_file(), f"{page}: {target}"


def test_configuration_reference_documents_fixtures_at_both_levels():
    configuration = (ROOT / "docs/reference/configuration.md").read_text()
    contracts_guide = (ROOT / "docs/guides/output-contracts.md").read_text()
    cli_reference = (ROOT / "docs/reference/cli.md").read_text()

    assert "## Contract fixtures" in configuration
    assert "same level as the `validation`" in configuration
    assert "inside that prompt" in configuration
    assert (
        "A prompt preset fills only keys left unset, under both `--prompt` and "
        "`--tests`. A prompt `provider_options` object replaces that dict; "
        "top-level presets then fill only the defaults that object left unset."
    ) in configuration
    assert (
        "A built-in test runs the same every time: its own presets expand into "
        "its own request, which replaces those keys of the run request"
    ) in configuration
    assert "presets fill the default request" not in configuration
    schema = (ROOT / "docs/reference/configuration-schema.md").read_text()
    assert (
        "| `temperature` | `0` without `request` and `presets`; otherwise "
        "provider default |"
    ) in schema
    assert "inside the prompt" in contracts_guide
    assert "top level or inside a custom prompt" in cli_reference


def test_custom_contract_examples_prove_their_fixtures_without_a_provider():
    for name in ("ticket-extraction", "intent-routing", "content-rule"):
        config = ROOT / f"examples/custom-contracts/{name}.json"
        prompt = json.loads(config.read_text())["prompts"][0]
        expectations = {fixture["expect"] for fixture in prompt["validation_fixtures"]}
        assert expectations == {"pass", "fail"}, name
        for flags in (["--contract-check"], ["--no-save"]):
            result = subprocess.run(
                [sys.executable, "-m", "llm_preflight", str(config), *flags],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            expected = 0 if flags == ["--contract-check"] else 3
            assert result.returncode == expected, (
                name,
                flags,
                result.stderr,
                result.stdout,
            )


def test_project_integration_guide_keeps_the_user_register():
    guide = (ROOT / "docs/getting-started/project-integration.md").read_text()

    for internal in ("pilot adoption", "team friction", "owner decision"):
        assert internal not in guide


def test_retirements_guide_documents_the_verdict_and_its_upkeep():
    guide = (ROOT / "docs/guides/retirements.md").read_text()
    readme = (ROOT / "README.md").read_text()
    docs_index = (ROOT / "docs/index.md").read_text()
    cli_reference = (ROOT / "docs/reference/cli.md").read_text()
    feature_map = (ROOT / "docs/FEATURE_MAP.md").read_text()
    agent_validation = (ROOT / "docs/automation/agent-validation.md").read_text()
    changelog = (ROOT / "CHANGELOG.md").read_text()

    assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in guide
    assert "`.gitignore`" in guide and "`--all`" in guide
    assert "| `--all` | off | With `--audit-source`" in cli_reference
    results_reference = (ROOT / "docs/reference/results.md").read_text()
    assert "`file_selection`" in results_reference.split("## Source audit JSON")[1]
    assert (
        "A built-in test's presets expand into its own request, which replaces "
        "those keys of the run request"
    ) in results_reference
    assert (
        "A custom prompt's `provider_options` object replaces that dict, and "
        "top-level presets fill only the defaults the prompt left unset"
    ) in results_reference
    assert (
        "Under `--tests`, `settings.request` and the dry-run request stay the "
        "parent request after top-level presets. A profile's own request and "
        "presets are not copied into those fields. The options sent with each "
        "prompt are the per-prompt `request_sha256`. Under `--prompt`, "
        "`settings.request` and the dry-run request are that merged send."
    ) in results_reference
    for status in ("`retired`", "`retiring`", "`stale`", "`active`", "`unknown`"):
        assert status in guide
    assert "30 days" in guide
    assert "provider-stated" in guide
    assert "## Release retirement review" in guide
    assert "platform.claude.com/docs/en/about-claude/model-deprecations" in guide
    assert "developers.openai.com/api/docs/deprecations" in guide
    assert "guides/retirements.md" in docs_index
    assert "llm-preflight --audit-source ." in readme
    model_change = (ROOT / "docs/guides/model-change.md").read_text()
    assert readme.index("python3 -m pip install llm-preflight") < readme.index(
        "llm-preflight --audit-source ."
    )
    assert (
        "llm-preflight --audit-source ." in model_change.split("## Common jobs", 1)[1]
    )
    assert "docs/guides/retirements.md" in readme
    assert (
        "retirement" in cli_reference.split("`--audit-source PATH`")[1].split("\n")[0]
    )
    assert "3 retiring," in cli_reference.split("| `--ci` |")[1].split("\n")[0]
    assert "retirement" in cli_reference.split("| `--doctor` |")[1].split("\n")[0]
    assert "retirement" in cli_reference.split("| `--dry-run` |")[1].split("\n")[0]
    assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in feature_map
    assert "retirement snapshot" in feature_map
    assert "`retirement`" in agent_validation
    validation_text = " ".join(agent_validation.split())
    assert "Report the dry-run `retirements` decision" in validation_text
    assert "`fail` means a selected model is retired" in validation_text
    assert (
        "`inconclusive` means one is retiring or its snapshot row is stale"
        in validation_text
    )
    assert "## 2.20.1" in changelog
    assert "retirement" in changelog.split("## 2.19.1")[0]


def test_stale_cliff_wording_spares_retired_models_and_names_the_date():
    guide = " ".join((ROOT / "docs/guides/retirements.md").read_text().split())
    changelog = " ".join((ROOT / "CHANGELOG.md").read_text().split())

    assert "every active model in the snapshot reports `stale`" in guide
    assert "exits 3 only with `--require-fresh-data`" in guide
    assert "retired models `1`" in guide
    assert "stale from the 31st day after the 2026-12-22 review date" in guide
    assert "returns 3 for every non-retired model in the snapshot" in changelog
    assert "2026-11-09" in changelog


def test_readme_links_the_retirement_guide_by_absolute_url():
    readme = (ROOT / "README.md").read_text()

    assert (
        "(https://github.com/feronovak/llm-preflight/blob/main/docs/guides/retirements.md)"
        in readme
    )
    assert "(docs/guides/retirements.md)" not in readme


def test_readme_links_only_absolute_urls_or_anchors_for_the_pypi_page():
    readme = (ROOT / "README.md").read_text()
    targets = re.findall(r"\]\(([^)\s]+)", readme)
    targets += re.findall(r"^\[[^\]]+\]:\s*(\S+)", readme, re.MULTILINE)
    targets += re.findall(r"(?:href|src)=[\"']([^\"']+)", readme)

    assert len(targets) > 40
    relative = [
        target for target in targets if not target.startswith(("https://", "#"))
    ]
    assert relative == []


def test_build_rating_requires_an_independent_rater_and_named_probes():
    rubric = (ROOT / "docs/development/build-rating.md").read_text()

    assert "Current rubric: `build-rating-5`" in rubric
    assert "Rubric: build-rating-5" in rubric
    assert "**Independent rater.**" in rubric
    assert "**Name the probe.**" in rubric
    assert "make release-freshness" in rubric
    assert "#independent-probe-based-build-ratings" in rubric


def test_readme_as_of_stamp_names_the_pyproject_version():
    readme = (ROOT / "README.md").read_text()
    stamp = re.search(r"\*\*As of:\*\* v(\d+\.\d+\.\d+)", readme)
    version = re.search(
        r'^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(), re.MULTILINE
    )

    assert stamp and version
    assert stamp.group(1) == version.group(1)


def test_build_rating_d4_fails_a_stale_readme():
    rubric = " ".join((ROOT / "docs/development/build-rating.md").read_text().split())

    assert "README `As of` stamp names the rated version" in rubric
    assert "every user-facing addition since the baseline tag" in rubric
    assert "stale stamp or a missing user-facing feature is `fail`" in rubric


def test_build_rating_defines_expiry_gate_five_and_the_verdict_split():
    rubric = " ".join((ROOT / "docs/development/build-rating.md").read_text().split())

    assert (
        "on the day after each distinct expiry date of the bundled snapshots "
        "(a snapshot row is stale once its age exceeds the 30-day window, i.e. "
        "from the 31st day after its `as_of` date, and the release gate and docs "
        "use that date;" in rubric
    )
    assert (
        "For a build that is not the intended release tag, mark this gate "
        "`not_due` and publication readiness `not_assessed`; for the intended "
        "tag, assess it before tagging and again after publication." in rubric
    )
    assert "For an unpublished build, mark this gate" not in rubric
    assert (
        "Gates 1–4 decide the build verdict and gate 5 decides publication "
        "readiness; a failed gate makes its verdict **blocked** regardless of "
        "total, and an unverified required gate makes it **unverified**, not "
        "ready." in rubric
    )


def test_changelog_canary_recovery_starts_the_new_ledger_on_the_seeding_run():
    changelog = " ".join((ROOT / "CHANGELOG.md").read_text().split())
    section = changelog.split("## 2.32.4")[1].split("## 2.32.3")[0]
    before_baseline, after_baseline = section.split("move the old baseline away")

    assert "--start-ledger" not in before_baseline
    assert "`--start-ledger`" in after_baseline.split("`canary accept`")[0]


def test_changelog_carries_open_known_issues_into_2_32_4():
    changelog = (ROOT / "CHANGELOG.md").read_text()

    def known_issues(version):
        section = changelog.split(f"## {version} - ")[1].split("\n## ")[0]
        return section.split("### Known issues")[1].strip().splitlines()

    current = known_issues("2.32.4")
    for issue in known_issues("2.32.3"):
        assert issue.replace("to 2.32.2:", "to 2.32.3:") in current
    assert any(
        line.startswith("- Also in 2.14.0 to 2.32.3: `--env NAME`") for line in current
    )


def test_changelog_carries_open_known_issues_into_2_32_5():
    changelog = (ROOT / "CHANGELOG.md").read_text()

    def section(version):
        return changelog.split(f"## {version} - ")[1].split("\n## ")[0]

    def known_issues(version):
        return section(version).split("### Known issues")[1].strip().splitlines()

    current = known_issues("2.32.5")
    for issue in known_issues("2.32.4"):
        if "`--env NAME`" not in issue:
            assert issue.replace("to 2.32.3:", "to 2.32.4:") in current
    assert not any("`--env NAME`" in issue for issue in current)
    assert "2.14.0 to 2.32.4" in section("2.32.5").split("### Known issues")[0]
    words = " ".join(section("2.32.5").split())
    assert "`--interactive` was affected in 2.14.0 to 2.20.1" in words
    assert "has loaded the right file since 2.21.0" in words
    assert "already loaded the right file" not in words
    breaking = words.split("Breaking:")[1]
    assert "a key found only there is missing" in breaking
    assert "exits 2" in breaking
    assert "pass `--env-file`" in breaking
    known = section("2.32.5").split("### Known issues")[1]
    for text in ("2027-01-02", "`snapshot_stale`", "`migrate`", "`retirement-pr`"):
        assert text in known
    assert "Without `--run` its exit code does not change" in known
    assert "`migrate --run` runs no smoke for these models and exits 1" in known
    (stale_rows,) = [line for line in known.splitlines() if "2027-01-02" in line]
    assert stale_rows.startswith(
        "- Also in 2.27.1 to 2.32.4 (2.27.1 and 2.27.2 have only the two Gemini "
        "rows, 2.27.3 to 2.27.5 all but the Amazon Bedrock row):"
    )


def test_changelog_carries_open_known_issues_into_2_32_6():
    changelog = (ROOT / "CHANGELOG.md").read_text()

    def known_issues(version):
        section = changelog.split(f"## {version} - ")[1].split("\n## ")[0]
        return section.split("### Known issues")[1].strip().splitlines()

    current = known_issues("2.32.6")
    for issue in known_issues("2.32.5"):
        # The retired rows that were going stale are re-read in 2.32.6.
        if "go stale on 2027-01-02" not in issue:
            assert issue.replace("to 2.32.4:", "to 2.32.5:") in current
    assert not any("2027-01-02" in issue for issue in current)
    for named in ("escaped quotes", "`cache_creation_input_tokens`", "2027-01-15"):
        assert any(
            named in issue.replace("prompt_tokens_details.", "") for issue in current
        )


def test_readme_new_section_names_what_2_34_1_changes_for_users():
    readme = (ROOT / "README.md").read_text().split("## New")[1].split("\n## ")[0]
    words = " ".join(readme.split())

    for text in (
        "`--ci --fail-on-call-sites`",
        "exit 1",
        "module-level constant",
        "`may_break`",
        "`refused_with`",
        "at most ten",
        "No model is new",
        "full 2.34.1 entries",
    ):
        assert text in words


def test_changelog_2_34_1_states_the_call_list_cap_and_unread_params():
    changelog = (ROOT / "CHANGELOG.md").read_text()
    section = " ".join(changelog.split("## 2.34.1 - ")[1].split("\n## ")[0].split())

    assert "at most ten" in section
    assert "where `params` cannot be read" in section


def test_changelog_carries_open_known_issues_into_2_34_0():
    changelog = (ROOT / "CHANGELOG.md").read_text()
    section = changelog.split("## 2.34.0 - ")[1].split("\n## ")[0]
    known = " ".join(section.split("### Known issues")[1].split())

    for text in (
        '"token_type"',
        "2.32.0 to 2.33.0: an `openai_compatible` entry",
        "`stream_options`",
        "`previous_response_id`",
        "unknown top-level config key",
        "two layouts",
        "escaped quotes",
        "`prompt_tokens_details.cache_creation_input_tokens`",
        "2027-01-15",
        "`snapshot row`",
        "attestation record",
        "`--models-data`",
        "alias that the bundle does not map",
        "not verified on a real runner",
        "call-site check",
        "does not expire a model's behaviour data",
        "a backtick or a pipe in a file path",
    ):
        assert text in known


def test_changelog_carries_open_known_issues_into_2_33_0():
    changelog = (ROOT / "CHANGELOG.md").read_text()
    section = changelog.split("## 2.33.0 - ")[1].split("\n## ")[0]
    known = " ".join(section.split("### Known issues")[1].split())

    for text in (
        '"token_type"',
        "2.32.0 to 2.32.6: an `openai_compatible` entry",
        "`stream_options`",
        "`previous_response_id`",
        "unknown top-level config key",
        "two layouts",
        "escaped quotes",
        "`prompt_tokens_details.cache_creation_input_tokens`",
        "2027-01-15",
        "`snapshot row`",
        "attestation record",
        "`--models-data`",
        "alias that the bundle does not map",
        "not verified on a real runner",
    ):
        assert text in known
    assert "`claude-3-5-sonnet-20241022`" in section


def test_changelog_names_the_receipts_a_changed_plan_shape_invalidates():
    changelog = " ".join((ROOT / "CHANGELOG.md").read_text().split())
    section = changelog.split("## 2.20.1")[1].split("## 2.20.0")[0]

    assert "now verify as `mismatch` (exit 1)" in section
    assert "re-approve" in section
    assert "`profiles` key" in section
    assert "give it no `next_command`" in section
    assert (
        "keeps hashing the same plan" not in (ROOT / "llm_preflight/cli.py").read_text()
    )


def test_agent_validation_report_list_includes_the_retirement_decision():
    guide = (ROOT / "docs/automation/agent-validation.md").read_text()
    allowed = " ".join(
        guide.split("An agent may:")[1].split("An agent must not:")[0].split()
    )

    assert "dry-run `retirements` decision" in allowed


def test_build_rating_revision_is_recorded_with_its_reason():
    rubric = " ".join((ROOT / "docs/development/build-rating.md").read_text().split())
    decisions = " ".join((ROOT / "docs/DECISIONS.md").read_text().split())

    assert "build-rating-3" in decisions
    assert "build-rating-4" in decisions
    assert "build-rating-5" in decisions
    assert "stale README" in decisions
    assert "expiry boundaries" in decisions
    assert "publication readiness" in decisions
    assert "build-rating-2" in rubric
    assert "weights and checkpoint set are unchanged" in rubric


PROOF_OF_PREFLIGHT_PAGES = (
    "docs/guides/proof-of-preflight.md",
    "docs/automation/ci.md",
    "docs/automation/github-action.md",
    "docs/guides/reports.md",
)
HONESTY_LINE = "It doesn't certify production behaviour. It proves the check was done."
FORBIDDEN_CLAIMS = re.compile(
    r"\bcertified\b|\bcertificates?\b|\bguarantee[ds]?\b|\bcompliant\b|nutrition label",
    re.IGNORECASE,
)


def _gate_reason_codes():
    """Every reason code the gate returns, each with its decision, read from
    attestation.py itself so a new code cannot miss the guide's table.

    A code is a candidate or blocking verdict, a literal `reason_code` in a
    report (whose literal `decision` names it), or a literal the gate assigns
    to `code`; only `fresh_pass` passes.
    """
    from llm_preflight import attestation

    codes = {
        code: "blocked"
        for code in [
            *(attestation._CANDIDATE_VERDICTS - {"pass"}),
            *attestation._BLOCKING_PRIORITY,
        ]
    }
    tree = ast.parse(Path(attestation.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            fields = {
                key.value: value.value
                for key, value in zip(node.keys, node.values, strict=True)
                if isinstance(key, ast.Constant) and isinstance(value, ast.Constant)
            }
            if isinstance(fields.get("reason_code"), str):
                codes[fields["reason_code"]] = fields.get("decision", "blocked")
        elif isinstance(node, ast.Assign):
            for target, value in _assignments(node):
                if isinstance(target, ast.Name) and target.id == "code":
                    branches = (
                        [value.body, value.orelse]
                        if isinstance(value, ast.IfExp)
                        else [value]
                    )
                    for branch in branches:
                        if isinstance(branch, ast.Constant):
                            codes.setdefault(branch.value, "blocked")
    codes["fresh_pass"] = "pass"
    return codes


def _assignments(node):
    """(target, value) pairs, unpacking `a, b = x, y`."""
    for target in node.targets:
        if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
            yield from zip(target.elts, node.value.elts, strict=True)
        else:
            yield target, node.value


def test_proof_of_preflight_guide_explains_the_record_commands_and_reason_codes():
    from llm_preflight.cli import _GATE_EXIT_CODES

    guide = (ROOT / "docs/guides/proof-of-preflight.md").read_text()
    table = guide.split("## Gate reason codes", 1)[1].split("\n## ", 1)[0]

    assert "**Last reviewed:** 2026-12-22 · **As of:** v2.34.1" in guide
    assert HONESTY_LINE in guide
    assert "pilot signs the preflight" in guide
    for command in (
        "llm-preflight attest results/run.json",
        "llm-preflight verify results/run.preflight.json",
        "llm-preflight gate benchmark.json --repository acme/app --records records",
    ):
        assert command in guide
    rows = re.findall(r"^\| `([a-z_]+)` \| ([a-z ]+) \| (\d) \|", table, re.MULTILINE)
    expected = _gate_reason_codes()
    decisions = {"pass": "pass", "blocked": "blocked", "undecided": "cannot decide"}
    assert {code for code, _, _ in rows} == set(expected)
    assert len(rows) == len(expected)
    for code, decision, exit_code in rows:
        assert decision == decisions[expected[code]], code
        assert int(exit_code) == _GATE_EXIT_CODES[expected[code]], code
    for heading in (
        "## What a record proves",
        "## Same selection, same repository",
        "## Private and public repositories",
        "## Freshness",
        "## When the gate blocks",
    ):
        assert heading in guide
    assert "30 days" in guide and "gh attestation verify" in guide
    for flag in ("--prompt", "--tests", "--profiles", "--env", "--migration-check"):
        assert f"`{flag}" in guide, flag
    assert "`--repository OWNER/NAME`" in guide and "`GITHUB_REPOSITORY`" in guide
    assert "GitHub Enterprise Cloud" in guide


def test_record_docs_separate_the_result_and_the_sealed_evidence_digests():
    results = " ".join((ROOT / "docs/reference/results.md").read_text().split())
    guide = " ".join((ROOT / "docs/guides/proof-of-preflight.md").read_text().split())
    reports = " ".join((ROOT / "docs/guides/reports.md").read_text().split())
    configuration_row = results.split("| `predicate.configuration` |", 1)[1]
    configuration_row = configuration_row.split("| `", 1)[0]

    assert "whose `sha256` digests are the result's `provenance`" not in results
    assert (
        "`llm-preflight/contract`, `llm-preflight/routes` and "
        "`llm-preflight/pricing` digests are the result's `provenance` fingerprints"
    ) in configuration_row
    assert (
        "`selection_sha256`, `decision_state`, `blocking_warnings` and "
        "`cost_confidence`"
    ) in configuration_row
    assert "the full `provenance`" not in results
    assert "`selectionSha256`" in results
    assert "| `selection_sha256` |" in results
    assert "does not make the gate pass" not in guide
    assert "without recomputing the checksum fails integrity" in guide
    assert "does not cover `checkedAt`" in guide
    assert "Only a signature checked with `gh attestation verify`" in guide
    assert "labelled `result evidence`" in reports


def test_mcp_gate_schema_names_every_gate_reason_code():
    from llm_preflight import mcp

    tools = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, ROOT
    )["result"]["tools"]
    gate = next(tool for tool in tools if tool["name"] == "gate")
    schema = gate["outputSchema"]["oneOf"][1]["properties"]
    codes = _gate_reason_codes()

    assert set(schema["reason_code"]["enum"]) == set(codes)
    verdicts = schema["records"]["items"]["properties"]["verdict"]["enum"]
    assert set(verdicts) == {
        *(
            code
            for code, decision in codes.items()
            if decision == "blocked" and code != "no_record"
        ),
        "pass",
        "record_error",
    }


def test_proof_of_preflight_pages_avoid_the_forbidden_claims():
    for page in PROOF_OF_PREFLIGHT_PAGES:
        claim = FORBIDDEN_CLAIMS.search((ROOT / page).read_text())
        assert claim is None, (page, claim)


def test_proof_of_preflight_guide_is_linked_from_every_entry_point():
    readme = (ROOT / "README.md").read_text()
    index = (ROOT / "docs/index.md").read_text()
    feature_map = (ROOT / "docs/FEATURE_MAP.md").read_text()
    docmap = (ROOT / "docs/DOCMAP.md").read_text()
    gate = readme.split("## CLI, CI, and MCP", 1)[1].split("\n## ", 1)[0]
    assert "docs/guides/proof-of-preflight.md" in gate
    assert "gh attestation verify" in gate
    assert "Protect the producer and gate workflows" in gate
    assert "merge policy" in gate
    assert (
        "synthetic"
        in readme.split("## Observed results on a support-routing contract", 1)[
            0
        ].lower()
    )
    assert "(guides/proof-of-preflight.md)" in index
    assert "`attestation.py`" in feature_map and "`report --format svg`" in feature_map
    action_row = feature_map.split("GitHub Marketplace Action", 1)[1].split("\n")[0]
    assert "`attest`" in action_row and "`sign`" in action_row
    assert "docs/guides/proof-of-preflight.md" in docmap


def test_gate_and_record_workflows_pin_every_action_and_the_package():
    ci = (ROOT / "docs/automation/ci.md").read_text()
    action_guide = (ROOT / "docs/automation/github-action.md").read_text()
    gate = ci.split("## Proof-of-preflight gate", 1)[1].split("\n## ", 1)[0]
    record = action_guide.split("## Proof of preflight", 1)[1].split("\n## ", 1)[0]

    for workflow in (gate, record):
        for reference in re.findall(r"uses: (\S+)", workflow):
            assert re.fullmatch(
                r"[\w.-]+/[\w./-]+@[0-9a-f]{40}",
                reference,
            ), reference
    assert "on:\n  pull_request:" in gate
    assert 'python -m pip install "llm-preflight==2.34.1"' in gate
    assert "not an available package or tag yet" not in gate
    assert "not an available package or tag yet" not in record
    gate_fence = gate.split("```yaml", 1)[1].split("```", 1)[0]
    record_fence = record.split("```yaml", 1)[1].split("```", 1)[0]
    assert "2.21.2" not in gate_fence
    assert "2.21.2" not in record_fence
    assert "`v2.22.1` release tag retains the `2.22.0` default" in record
    assert "llm-preflight gate benchmark.json --smoke --records records" in gate
    assert "gh attestation verify" in gate
    assert "--predicate-type https://in-toto.io/attestation/test-result/v0.1" in gate
    assert 'attest: "true"' in record and 'sign: "true"' in record
    assert 'package-version: "2.34.1"' in record
    assert "id-token: write" in record and "attestations: write" in record
    assert HONESTY_LINE in record


def test_documented_gate_takes_records_from_main_only():
    """A branch anyone can push must never produce a record the gate accepts:
    the gate reads only runs of the record workflow on `main`, and a pull
    request is recorded by a maintainer dispatching that workflow from `main`
    against the pull request's head commit."""
    ci = (ROOT / "docs/automation/ci.md").read_text()
    action_guide = (ROOT / "docs/automation/github-action.md").read_text()
    gate = ci.split("## Proof-of-preflight gate", 1)[1].split("\n## ", 1)[0]
    record = action_guide.split("## Proof of preflight", 1)[1].split("\n## ", 1)[0]

    assert "head_ref" not in gate and "HEAD_REF" not in gate
    assert "for event in push workflow_dispatch; do" in gate
    assert '--branch main --event "$event"' in gate
    assert "--source-ref refs/heads/main" in gate
    assert (
        '--signer-workflow "$GITHUB_REPOSITORY/.github/workflows/'
        'llm-preflight-record.yml"'
    ) in gate
    assert "  workflow_dispatch:\n    inputs:\n      commit:" in record
    assert "ref: ${{ inputs.commit || github.sha }}" in record
    assert "persist-credentials: false" in record
    # The risk of a dispatched run is stated where a maintainer starts it.
    assert "base_url" in record and "api_key_env" in record


def test_report_gallery_gate_demo_blocks_without_ci_evidence(monkeypatch):
    """Execute the advertised offline gate demo, including its nonzero exit."""
    gallery = (ROOT / "examples/reports/README.md").read_text()
    section = gallery.split("## Try the merge gate without a provider", 1)[1]
    command = re.search(r"```bash\n(.*?)\n```", section, re.DOTALL).group(1)
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/app")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    result = subprocess.run(
        ["bash", "-c", command], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert result.returncode == 1, result.stderr + result.stdout
    decision = json.loads(result.stdout)
    assert decision["decision"] == "blocked"
    assert decision["reason_code"] == "no_record"
    assert decision["records"] == []


def test_default_template_interactive_and_cli_communication_examples(tmp_path):
    import shlex

    guide = (ROOT / "docs/guides/interactive-runs.md").read_text()
    walkthrough = guide.split("## Default template walkthrough", 1)[1].split(
        "\n## ", 1
    )[0]
    communication = guide.split("## CLI JSON communication", 1)[1].split("\n## ", 1)[0]
    config_path = tmp_path / "benchmark.json"

    def execute(command, *, answers=None):
        arguments = shlex.split(command)
        assert arguments.pop(0) == "llm-preflight"
        if arguments == ["init"]:
            arguments.append(str(config_path))
        else:
            assert arguments[0] == "benchmark.json"
            arguments[0] = str(config_path)
        return subprocess.run(
            [sys.executable, "-m", "llm_preflight", *arguments],
            cwd=ROOT,
            input=answers,
            capture_output=True,
            text=True,
            check=False,
        )

    commands = (
        re.search(r"```bash\n(.*?)\n```", walkthrough, re.DOTALL).group(1).splitlines()
    )
    initialized = execute(commands[0])
    assert initialized.returncode == 0, initialized.stderr
    config = json.loads(config_path.read_text())
    assert config["prompt"] == "Reply with ok."
    assert config["validation"] == {"exact": "ok"}
    assert {model["provider"] for model in config["models"]} == {"mock"}
    interactive = execute(commands[1], answers="all\n\n\n4\nr\ny\n")
    assert interactive.returncode == 3, interactive.stdout + interactive.stderr
    assert "Tests: config prompt" in interactive.stdout
    assert "Run local mock benchmark?" in interactive.stdout
    assert "API OK / TEST OK" in interactive.stdout
    assert "Decision: inconclusive (exit 3)" in interactive.stdout

    commands = (
        re.search(r"```bash\n(.*?)\n```", communication, re.DOTALL)
        .group(1)
        .splitlines()
    )
    excerpts = [
        json.loads(block)
        for block in re.findall(r"```json\n(.*?)\n```", communication, re.DOTALL)
    ]
    assert len(commands) == len(excerpts) == 2

    def assert_excerpt(actual, expected):
        for key, value in expected.items():
            if isinstance(value, dict):
                assert_excerpt(actual[key], value)
            else:
                assert actual[key] == value

    for command, excerpt, status in zip(commands, excerpts, (0, 3), strict=True):
        result = execute(command)
        assert result.returncode == status, result.stdout + result.stderr
        assert_excerpt(json.loads(result.stdout), excerpt)


def test_readme_embeds_both_current_terminal_recordings():
    readme = (ROOT / "README.md").read_text()
    introduction = readme.split("## Observed results on a support-routing contract", 1)[
        0
    ]
    embedded = re.findall(
        r"!\[[^\]]*\]\(https://raw\.githubusercontent\.com/feronovak/"
        r"llm-preflight/main/docs/images/([^)]+)\)",
        introduction,
    )
    assert embedded == [
        "contract-check-session.gif",
        "default-template-evidence-session.gif",
    ]
    for name in embedded:
        assert (ROOT / "docs/images" / name).read_bytes().startswith(b"GIF89a")
    assert "contract-break.svg" not in introduction
    gallery = (ROOT / "examples/reports/README.md").read_text()
    assert "../../docs/images/contract-break.svg" in gallery


def test_readme_contract_check_demo_passes_then_fails_when_billing_becomes_sales(
    tmp_path,
):
    readme = (ROOT / "README.md").read_text()
    step = readme.split("### 1. Catch an invalid response", 1)[1].split("\n### ", 1)[0]
    config = re.search(r"```json\n(.*?)\n```", step, re.DOTALL)
    assert config is not None
    assert "llm-preflight routing.json --contract-check --no-env-file" in step
    expected = {"billing": 0, "technical": 0, "sales": 1}
    for response, code in expected.items():
        path = tmp_path / f"{response}.json"
        path.write_text(
            config.group(1).replace(
                '"response": "billing", "expect": "pass"',
                f'"response": "{response}", "expect": "pass"',
            )
        )
        result = subprocess.run(
            [sys.executable, "-m", "llm_preflight", str(path)]
            + ["--contract-check", "--no-env-file"],
            cwd=tmp_path,
            env={"PATH": str(Path(sys.executable).parent), "PYTHONPATH": str(ROOT)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == code, result.stdout + result.stderr


def test_readme_first_run_is_the_isolated_mock_contract_demo(tmp_path):
    readme = (ROOT / "README.md").read_text()
    quickstart = readme.split("### 2. Now a mock benchmark run", 1)[1].split(
        "\n### ", 1
    )[0]
    block = re.search(r"```bash\n(.*?)\n```", quickstart, re.DOTALL)
    assert block is not None
    commands = [
        line
        for line in block.group(1).splitlines()
        if line.startswith("llm-preflight ")
    ]
    assert commands == [
        "llm-preflight init",
        "llm-preflight benchmark.json --no-save --no-env-file",
    ]
    # The no-key walkthrough must not read an existing project's env file.
    (tmp_path / ".env.production").write_text("not a valid environment assignment\n")
    for command, expected in zip(commands, (0, 3)):
        result = subprocess.run(
            [sys.executable, "-m", "llm_preflight", *command.split()[1:]],
            cwd=tmp_path,
            env={"PATH": str(Path(sys.executable).parent), "PYTHONPATH": str(ROOT)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == expected, result.stdout + result.stderr
    assert re.search(r"local-mock\s*│\s*PASS\s*│\s*-", result.stdout)
    assert "Decision: inconclusive (exit 3)" in result.stdout
    assert "Mock-only runs do not provide live-provider evidence." in result.stdout
    config = json.loads((tmp_path / "benchmark.json").read_text())
    assert config["validation"] == {"exact": "ok"}
    assert config["models"][0]["response"] == "ok"
    assert not list((tmp_path / "results").glob("*.json"))
    assert not list((tmp_path / "results").glob("*.md"))


def test_measured_model_image_is_reproducible(tmp_path):
    output = tmp_path / "models.svg"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/render_measured_models.py"),
            "--output",
            str(output),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        output.read_bytes()
        == (ROOT / "docs/images/measured-models-2026-11-11.svg").read_bytes()
    )
    output.write_text("outdated image")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/render_measured_models.py"),
            "--output",
            str(output),
            "--check",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert output.read_text() == "outdated image"


def test_docs_home_routes_to_runnable_first_tasks():
    home = (ROOT / "docs/index.md").read_text()
    start = home.split("## Start here", 1)[1].split("\n## ", 1)[0]
    targets = re.findall(r"\]\(([^)]+)\)", start)
    assert set(targets) == {
        "getting-started/safe-demo.md",
        "getting-started/project-integration.md",
        "guides/model-change.md",
        "automation/ci.md",
        "automation/mcp.md",
    }
    for target in targets:
        assert (ROOT / "docs" / target).is_file()


def test_measured_image_accepts_new_native_and_routed_evidence(tmp_path):
    import xml.etree.ElementTree as ET

    source = json.loads(
        (ROOT / "docs/data/model-comparison-2026-10-14.json").read_text()
    )
    row = source["rows"][0].copy()
    row.update(
        model="deepseek-flash",
        display_name="DeepSeek Flash",
        route="DeepSeek (native)",
        observed_on="2026-10-20",
        valid=10,
        api_successful=12,
        api_failures=4,
        contract_failures=2,
        estimated_cost_usd=None,
        cost_coverage={"known_requests": 0},
    )
    routed = {**row, "route": "OpenRouter / Relace"}
    source.update(display_title="Native & routed <checks>", rows=[row, routed])
    data = tmp_path / "new-comparison.json"
    data.write_text(json.dumps(source))
    output = tmp_path / "new-models.svg"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/render_measured_models.py"),
            "--data",
            str(data),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    image = ET.fromstring(output.read_bytes())
    ns = {"svg": "http://www.w3.org/2000/svg"}
    rows = image.findall("svg:g[@data-model]", ns)
    assert len(rows) == 2
    cells = [
        ["".join(cell.itertext()) for cell in row.findall("svg:text", ns)]
        for row in rows
    ]
    assert {row[0] for row in cells} == {
        "DeepSeek Flash · DeepSeek (native)",
        "DeepSeek Flash · OpenRouter / Relace",
    }
    assert all(row[1:] == ["10/12", "4", row[3], "—"] for row in cells)
    text = "".join(image.itertext())
    assert f"2 models · {row['requests']} requests each · as of 2026-10-20" in text
    assert "Last update" not in text
    assert image.find("svg:title", ns).text == "Native & routed <checks>"


def test_measured_image_refuses_a_misleading_common_cost_denominator(tmp_path):
    source = json.loads(
        (ROOT / "docs/data/model-comparison-2026-10-14.json").read_text()
    )
    source["rows"][0]["requests"] = 8
    data = tmp_path / "mixed-request-counts.json"
    data.write_text(json.dumps(source))
    output = tmp_path / "models.svg"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/render_measured_models.py"),
            "--data",
            str(data),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "same positive request count" in result.stderr
    assert not output.exists()


def test_mcp_first_plan_example_matches_the_server(tmp_path):
    from llm_preflight import mcp
    from llm_preflight.cli import _starter_config

    page = (ROOT / "docs/automation/mcp.md").read_text()
    section = page.split("## Try a local planning request", 1)[1].split("\n## ", 1)[0]
    request, excerpt = [
        json.loads(block)
        for block in re.findall(r"```json\n(.*?)\n```", section, re.DOTALL)
    ]
    (tmp_path / "benchmark.json").write_text(json.dumps(_starter_config()))
    response = mcp._response(request, tmp_path)["result"]["structuredContent"]
    assert {key: response[key] for key in excerpt} == excerpt
    assert response["ok"] is True


def test_visual_specification_covers_images_and_machine_style():
    import xml.etree.ElementTree as ET

    spec = (ROOT / "docs/development/visual-assets.md").read_text()
    for folder in ("docs/images", "tests/fixtures/cards", "examples/vision"):
        for path in (ROOT / folder).iterdir():
            if path.suffix in {".svg", ".gif", ".png", ".mp4"}:
                assert path.stem in spec, path
    style = json.loads((ROOT / "docs/images/style.json").read_text())
    image = ET.parse(ROOT / "docs/images/measured-models-2026-11-11.svg").getroot()
    assert image.get("width") == str(style["measured_models"]["width"])
    assert image.get("font-family") == style["fonts"]["sans"]
    assert "scripts/render_measured_models.py" in spec
    assert "native" in spec and "OpenRouter" in spec


def test_measured_image_rejects_invalid_cost_evidence(tmp_path):
    source = json.loads(
        (ROOT / "docs/data/model-comparison-2026-10-14.json").read_text()
    )
    data = tmp_path / "invalid-cost.json"
    output = tmp_path / "models.svg"
    for invalid in (-0.01, float("nan"), float("inf")):
        source["rows"][0]["estimated_cost_usd"] = invalid
        data.write_text(json.dumps(source))
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/render_measured_models.py"),
                "--data",
                str(data),
                "--output",
                str(output),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 2
        assert "finite nonnegative" in result.stderr
        assert not output.exists()


def test_measured_image_keeps_a_full_cohort_in_one_image(
    tmp_path,
):
    import xml.etree.ElementTree as ET

    source = json.loads(
        (ROOT / "docs/data/model-comparison-2026-10-14.json").read_text()
    )
    source["rows"] = [
        {
            **source["rows"][0],
            "model": f"fixture-model-{index}",
            "display_name": f"Fixture model {index}",
            "requests": 8,
            "api_successful": 8,
            "valid": 8,
        }
        for index in range(19)
    ]
    data = tmp_path / "cohort.json"
    data.write_text(json.dumps(source))
    ns = {"svg": "http://www.w3.org/2000/svg"}
    output = tmp_path / "all-models.svg"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/render_measured_models.py"),
            "--data",
            str(data),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    image = ET.parse(output).getroot()
    rows = image.findall("svg:g[@data-model]", ns)
    seen = [row.get("data-model") for row in rows]
    assert "part " not in image.find("svg:title", ns).text
    layout = json.loads((ROOT / "docs/images/style.json").read_text())[
        "measured_models"
    ]
    assert int(image.get("height")) == (
        layout["table_top"]
        + layout["row_height"] * 19
        + layout["group_height"]
        + layout["footer_height"]
    )
    assert len(seen) == len(set(seen)) == 19
    assert set(seen) == {f"Fixture model {index}" for index in range(19)}


def test_latest_comparison_keeps_the_approved_low_cost_contract_and_private_raw_evidence():
    data = json.loads((ROOT / "docs/data/model-comparison-2026-10-29.json").read_text())
    source = json.loads((ROOT / data["method"]["case_source"]).read_text())
    case_hash = hashlib.sha256(
        json.dumps(source["prompts"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert data["method"]["case_set_sha256"] == case_hash
    assert len(data["rows"]) == 19
    assert data["approved_maximum_requests"] == 152
    assert data["approved_maximum_token_estimate_usd"] <= 1.64
    assert data["method"]["suite_repetitions"] == 1 and data["method"]["warmups"] == 0
    assert data["method"]["attempts"] == 1
    for row in data["rows"]:
        assert row["requests"] == 8 and row["retry_count"] == 0
        assert row["api_successful"] + row["api_failures"] == 8
        assert row["valid"] + row["contract_failures"] == row["api_successful"]
        assert row["request"]["max_output_tokens"] == 1024
        assert row["request"]["retry"]["max_attempts"] == 1
        assert row["observed_on"] == "2026-10-29"
        assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
        if row["decision"] == "pass":
            assert row["valid"] == row["cost_coverage"]["known_requests"] == 8
    for field in (
        "requests",
        "api_successful",
        "api_failures",
        "valid",
        "contract_failures",
        "retry_count",
    ):
        assert data["totals"][field] == sum(row[field] for row in data["rows"])
    if any(row["estimated_cost_usd"] is None for row in data["rows"]):
        assert data["totals"]["estimated_cost_usd"] is None
    assert math.isclose(
        data["totals"]["known_cost_subtotal_usd"],
        sum(row["known_cost_subtotal_usd"] or 0 for row in data["rows"]),
    )
    for marker in ("/home/", "scratchpad/", '"response":', '"api_key":', '"user_id":'):
        assert marker not in json.dumps(data)


def test_default_measured_image_adds_the_later_runs_without_redating_earlier_rows():
    from scripts.render_measured_models import table_rows

    rows = table_rows(load_measured_data())
    later = [
        row
        for day in (
            "2026-11-11-five-models",
            "2026-11-11",
            "2026-11-11-flash-lite",
            "2026-11-13",
            "2026-11-17",
            "2026-11-18",
            "2026-11-18-gpt-6-2-astra",
            "2026-11-18-glm-5.3",
            "2026-11-18-glm-5.3-flashx",
            "2026-11-18-glm-5.3-flash",
            "2026-11-18-kimi-k3.1-pro",
            "2026-11-19",
            "2026-12-04",
            "2026-12-08",
            "2026-12-12",
            "2026-12-19-gemini-helium",
            "2026-12-19-mistral-5-flash",
            "2026-12-19-mistral-5-nano",
            "2026-12-22-claude-opus-5-6",
            "2026-12-22-claude-sonnet-5-6",
        )
        for row in json.loads(
            (ROOT / f"docs/data/model-comparison-{day}.json").read_text()
        )["rows"]
    ]
    assert len(rows) == 38
    names = [row["name"] for row in rows]
    assert names.index("Claude Fable 5.2") + 1 == names.index("Claude Fable 5.1")
    assert names.index("Gemini 4 Hydrogen") == names.index("Gemini 4 Carbon") + 1
    assert {row["date"] for row in rows} == {
        "2026-10-29",
        "2026-11-11",
        "2026-11-13",
        "2026-11-17",
        "2026-11-18",
        "2026-11-19",
        "2026-12-04",
        "2026-12-08",
        "2026-12-12",
        "2026-12-19",
        "2026-12-22",
    }
    assert len([row for row in rows if row["date"] == "2026-10-29"]) == 15
    assert len([row for row in rows if row["date"] != "2026-10-29"]) == len(later) - 1


def test_measured_rows_never_split_a_provider_inside_a_result_group():
    from scripts.render_measured_models import table_rows

    rows = table_rows(load_measured_data())
    for group in {row["group"] for row in rows}:
        routes = [row["route"] for row in rows if row["group"] == group]
        seen = [route for i, route in enumerate(routes) if routes[i - 1 : i] != [route]]
        assert len(seen) == len(set(seen)), (group, routes)
    names = [row["name"] for row in rows]
    assert names.index("Gemini 4 Carbon") == names.index("Gemini 4 Argon") + 1
    assert names.index("Qwen 3.8 Flash") == names.index("Qwen 3.8 Max") + 1


def test_added_comparison_row_keeps_the_approved_bounds_and_settings():
    data = json.loads((ROOT / "docs/data/model-comparison-2026-11-11.json").read_text())
    base = json.loads((ROOT / "docs/data/model-comparison-2026-10-29.json").read_text())
    assert data["approved_maximum_requests"] == 8
    assert (
        data["planned_maximum_token_estimate_usd"]
        <= data["approved_maximum_token_estimate_usd"]
        <= 0.35
    )
    assert data["method"]["case_set_sha256"] == base["method"]["case_set_sha256"]
    (row,) = data["rows"]
    assert row["model"] == "claude-fable-5-2" and row["observed_on"] == "2026-11-11"
    assert row["requests"] == 8 and row["retry_count"] == 0
    assert row["valid"] + row["contract_failures"] == row["api_successful"]
    assert row["request"] == base["rows"][4]["request"]
    assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
    assert data["totals"]["known_cost_subtotal_usd"] == row["known_cost_subtotal_usd"]
    for marker in ("/home/", "scratch", '"response":', '"api_key":'):
        assert marker not in json.dumps(data)


def test_mistral_greedy_sampling_capture_backs_the_guide_claim():
    name = "mistral-large-4-0-greedy-sampling-400-2026-11-13.json"
    text = (ROOT / "docs/data" / name).read_text()
    data = json.loads(text)
    assert data["model"] == "mistral-large-4-0" and data["http_status"] == 400
    assert data["error_body"]["code"] == "3054"
    assert data["error_body"]["type"] == "invalid_request_greedy_sampling"
    assert data["request"]["temperature"] == 0 and "top_p" not in data["request"]
    for marker in ("/home/", "scratch", '"api_key":', "Bearer"):
        assert marker not in text
    guide = (ROOT / "docs/guides/native-providers.md").read_text()
    assert f"../data/{name}" in guide
    assert name in (ROOT / "docs/data/README.md").read_text()


def test_hydrogen_row_keeps_the_approved_bounds_and_settings():
    data = json.loads((ROOT / "docs/data/model-comparison-2026-11-13.json").read_text())
    smoke = json.loads(
        (ROOT / "docs/data/gemini-4-hydrogen-smoke-2026-11-13.json").read_text()
    )
    base = json.loads((ROOT / "docs/data/model-comparison-2026-10-29.json").read_text())
    assert data["approved_maximum_requests"] == 30
    assert data["totals"]["requests"] + smoke["requests"] <= 30
    assert data["planned_maximum_token_estimate_usd"] <= 1.0
    assert data["method"]["case_set_sha256"] == base["method"]["case_set_sha256"]
    (row,) = data["rows"]
    assert row["model"] == "gemini-4-hydrogen" and row["requests"] == 8
    assert row["retry_count"] == 0 and row["request"] == base["rows"][9]["request"]
    assert row["valid"] + row["contract_failures"] == row["api_successful"]
    assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
    assert data["totals"]["known_cost_subtotal_usd"] == row["known_cost_subtotal_usd"]
    assert smoke["thinking_levels_checked_offline"]["MINIMAL"].startswith("rejected")
    for payload in (data, smoke):
        for marker in ("/home/", "scratch", '"response":', '"api_key":'):
            assert marker not in json.dumps(payload)


def test_qwen4_max_row_keeps_the_approved_bounds_and_settings():
    data = json.loads((ROOT / "docs/data/model-comparison-2026-11-17.json").read_text())
    base = json.loads((ROOT / "docs/data/model-comparison-2026-10-29.json").read_text())
    assert data["approved_maximum_requests"] == 8
    assert data["planned_maximum_token_estimate_usd"] <= 0.2
    assert data["method"]["case_set_sha256"] == base["method"]["case_set_sha256"]
    (row,) = data["rows"]
    assert row["model"] == "qwen4-max" and row["requests"] == 8
    (qwen,) = (r for r in base["rows"] if r["model"] == "qwen3.8-max")
    assert row["retry_count"] == 0 and row["request"] == qwen["request"]
    assert row["valid"] + row["contract_failures"] == row["api_successful"]
    assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
    assert data["totals"]["known_cost_subtotal_usd"] == row["known_cost_subtotal_usd"]
    for marker in ("/home/", "scratch", '"response":', '"api_key":'):
        assert marker not in json.dumps(data)


def test_gpt_6_2_sol_row_keeps_the_approved_bounds_and_settings():
    data = json.loads((ROOT / "docs/data/model-comparison-2026-11-18.json").read_text())
    base = json.loads((ROOT / "docs/data/model-comparison-2026-10-29.json").read_text())
    assert data["approved_maximum_requests"] == 8
    assert data["planned_maximum_token_estimate_usd"] <= 0.3
    assert data["method"]["case_set_sha256"] == base["method"]["case_set_sha256"]
    (row,) = data["rows"]
    assert row["model"] == "gpt-6.2-sol" and row["requests"] == 8
    (sol,) = (r for r in base["rows"] if r["model"] == "gpt-6.1-sol")
    assert row["retry_count"] == 0 and row["request"] == sol["request"]
    assert row["valid"] + row["contract_failures"] == row["api_successful"]
    assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
    assert data["totals"]["known_cost_subtotal_usd"] == row["known_cost_subtotal_usd"]
    for marker in ("/home/", "scratch", '"response":', '"api_key":'):
        assert marker not in json.dumps(data)


def test_gpt_6_2_astra_row_keeps_the_approved_bounds_and_settings():
    path = ROOT / "docs/data/model-comparison-2026-11-18-gpt-6-2-astra.json"
    data = json.loads(path.read_text())
    base = json.loads((ROOT / "docs/data/model-comparison-2026-10-29.json").read_text())
    assert data["approved_maximum_requests"] == 8
    assert data["planned_maximum_token_estimate_usd"] <= 0.4
    assert data["method"]["case_set_sha256"] == base["method"]["case_set_sha256"]
    (row,) = data["rows"]
    assert row["model"] == "gpt-6.2-astra" and row["requests"] == 8
    (astra,) = (r for r in base["rows"] if r["model"] == "gpt-6-astra")
    assert row["retry_count"] == 0 and row["request"] == astra["request"]
    assert row["valid"] + row["contract_failures"] == row["api_successful"]
    assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
    assert data["totals"]["known_cost_subtotal_usd"] == row["known_cost_subtotal_usd"]
    for marker in ("/home/", "scratch", '"response":', '"api_key":'):
        assert marker not in json.dumps(data)


def test_minimax_m4_row_keeps_the_approved_bounds_and_settings():
    text = (ROOT / "docs/data/model-comparison-2026-12-04.json").read_text()
    data = json.loads(text)
    base = json.loads((ROOT / "docs/data/model-comparison-2026-10-29.json").read_text())
    five = json.loads(
        (ROOT / "docs/data/model-comparison-2026-11-11-five-models.json").read_text()
    )
    assert data["approved_maximum_requests"] == 8
    assert (
        data["planned_maximum_token_estimate_usd"]
        <= data["approved_maximum_token_estimate_usd"]
        <= 0.4
    )
    assert data["method"]["case_set_sha256"] == base["method"]["case_set_sha256"]
    (row,) = data["rows"]
    assert row["model"] == "MiniMax-M4" and row["requests"] == 8
    (m3,) = (r for r in five["rows"] if r["model"] == "MiniMax-M3")
    assert row["retry_count"] == 0 and row["request"] == m3["request"]
    assert row["valid"] + row["contract_failures"] == row["api_successful"]
    assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
    assert data["totals"]["known_cost_subtotal_usd"] == row["known_cost_subtotal_usd"]
    for marker in ("/home/", "scratch", '"response":', '"api_key":'):
        assert marker not in text
    guide = (ROOT / "docs/guides/observed-model-comparison.md").read_text()
    section = guide.split("## 2026-12-04 MiniMax M4", 1)[1].split("\n## ", 1)[0]
    assert "../data/model-comparison-2026-12-04.json" in section
    assert (
        f"| MiniMax | `MiniMax-M4` | 8/8 | 8/8 | "
        f"{row['mean_latency_seconds']:.3f}s | ${row['estimated_cost_usd']:.6f} |"
    ) in section
    providers = (ROOT / "docs/guides/native-providers.md").read_text()
    assert (
        "| `minimax` | `MiniMax-M4` | `MINIMAX_API_KEY` | "
        "[MiniMax M4](../../examples/minimax-m4.json) |"
    ) in providers


def test_gpt_6_3_astra_row_keeps_the_approved_bounds_and_settings():
    text = (ROOT / "docs/data/model-comparison-2026-12-12.json").read_text()
    data = json.loads(text)
    base = json.loads((ROOT / "docs/data/model-comparison-2026-10-29.json").read_text())
    prior = json.loads(
        (ROOT / "docs/data/model-comparison-2026-11-18-gpt-6-2-astra.json").read_text()
    )
    assert data["approved_maximum_requests"] == 8
    assert (
        data["planned_maximum_token_estimate_usd"]
        <= data["approved_maximum_token_estimate_usd"]
        <= 0.4
    )
    assert data["method"]["case_set_sha256"] == base["method"]["case_set_sha256"]
    (row,) = data["rows"]
    assert row["model"] == row["observed_model"] == "gpt-6.3-astra"
    assert row["requests"] == 8 and row["retry_count"] == 0
    assert row["request"] == prior["rows"][0]["request"]
    assert row["valid"] + row["contract_failures"] == row["api_successful"]
    assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
    assert data["totals"]["known_cost_subtotal_usd"] == row["known_cost_subtotal_usd"]
    for marker in ("/home/", "scratch", '"response":', '"api_key":'):
        assert marker not in text
    guide = (ROOT / "docs/guides/observed-model-comparison.md").read_text()
    section = guide.split("## 2026-12-12 GPT-6.3 Astra", 1)[1].split("\n## ", 1)[0]
    assert "../data/model-comparison-2026-12-12.json" in section
    assert (
        f"| OpenAI | `gpt-6.3-astra` | 8/8 | 8/8 | "
        f"{row['mean_latency_seconds']:.3f}s | ${row['estimated_cost_usd']:.6f} |"
    ) in section


def test_glm_5_4_row_keeps_the_approved_bounds_and_settings():
    text = (ROOT / "docs/data/model-comparison-2026-12-08.json").read_text()
    data = json.loads(text)
    base = json.loads((ROOT / "docs/data/model-comparison-2026-10-29.json").read_text())
    glm = json.loads(
        (ROOT / "docs/data/model-comparison-2026-11-18-glm-5.3.json").read_text()
    )
    assert data["approved_maximum_requests"] == 8
    assert (
        data["planned_maximum_token_estimate_usd"]
        <= data["approved_maximum_token_estimate_usd"]
        <= 0.4
    )
    assert data["method"]["case_set_sha256"] == base["method"]["case_set_sha256"]
    (row,) = data["rows"]
    assert row["model"] == row["observed_model"] == "glm-5.4"
    assert row["requests"] == 8 and row["retry_count"] == 0
    assert row["request"] == glm["rows"][0]["request"]
    assert row["valid"] + row["contract_failures"] == row["api_successful"]
    assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
    assert data["totals"]["known_cost_subtotal_usd"] == row["known_cost_subtotal_usd"]
    for marker in ("/home/", "scratch", '"response":', '"api_key":'):
        assert marker not in text
    guide = (ROOT / "docs/guides/observed-model-comparison.md").read_text()
    section = guide.split("## 2026-12-08 GLM 5.4", 1)[1].split("\n## ", 1)[0]
    assert "../data/model-comparison-2026-12-08.json" in section
    assert (
        f"| Z.ai | `glm-5.4` | 8/8 | 8/8 | "
        f"{row['mean_latency_seconds']:.3f}s | ${row['estimated_cost_usd']:.6f} |"
    ) in section


def test_gemini_helium_row_keeps_the_approved_bounds_and_settings():
    text = (
        ROOT / "docs/data/model-comparison-2026-12-19-gemini-helium.json"
    ).read_text()
    data = json.loads(text)
    source = json.loads((ROOT / "examples/gpt-6.1-sol-comparison.json").read_text())
    case_hash = hashlib.sha256(
        json.dumps(source["prompts"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert data["approved_maximum_requests"] == 8
    assert (
        data["planned_maximum_token_estimate_usd"]
        <= data["approved_maximum_token_estimate_usd"]
        <= 0.4
    )
    assert data["method"]["case_source"] == "examples/gpt-6.1-sol-comparison.json"
    assert data["method"]["case_set_sha256"] == case_hash
    assert data["method"]["case_count"] == len(source["prompts"]) == 8
    (row,) = data["rows"]
    assert row["model"] == row["observed_model"] == "gemini-helium"
    assert row["requests"] == 8 and row["retry_count"] == 0
    assert row["request"]["max_output_tokens"] == 1024
    assert row["request"]["retry"] == {"max_attempts": 1}
    assert row["valid"] + row["contract_failures"] == row["api_successful"]
    assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
    assert data["totals"]["known_cost_subtotal_usd"] == row["known_cost_subtotal_usd"]
    for marker in ("/home/", "scratch", '"response":', '"api_key":'):
        assert marker not in text
    guide = (ROOT / "docs/guides/observed-model-comparison.md").read_text()
    section = guide.split("## 2026-12-19 Gemini Helium", 1)[1].split("\n## ", 1)[0]
    assert "../data/model-comparison-2026-12-19-gemini-helium.json" in section
    assert (
        f"| Gemini | `gemini-helium` | 8/8 | 8/8 | "
        f"{row['mean_latency_seconds']:.3f}s | ${row['estimated_cost_usd']:.6f} |"
    ) in section


def test_claude_opus_5_6_row_keeps_the_approved_bounds_and_settings():
    text = (
        ROOT / "docs/data/model-comparison-2026-12-22-claude-opus-5-6.json"
    ).read_text()
    data = json.loads(text)
    source = json.loads((ROOT / "examples/current-model-comparison.json").read_text())
    case_hash = hashlib.sha256(
        json.dumps(source["prompts"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert data["approved_maximum_requests"] == 8
    assert (
        data["planned_maximum_token_estimate_usd"]
        <= data["approved_maximum_token_estimate_usd"]
        <= 0.4
    )
    assert data["method"]["case_source"] == "examples/current-model-comparison.json"
    assert data["method"]["case_set_sha256"] == case_hash
    assert data["method"]["case_count"] == len(source["prompts"]) == 8
    (row,) = data["rows"]
    assert row["model"] == row["observed_model"] == "claude-opus-5-6"
    assert row["requests"] == 8 and row["retry_count"] == 0
    assert row["request"]["max_output_tokens"] == 1024
    assert row["request"]["retry"] == {"max_attempts": 1}
    options = row["request"]["provider_options"]["anthropic"]
    assert options == {"output_config": {"effort": "low"}}
    assert row["valid"] + row["contract_failures"] == row["api_successful"]
    assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
    assert data["totals"]["known_cost_subtotal_usd"] == row["known_cost_subtotal_usd"]
    for marker in ("/home/", "scratch", '"response":', '"api_key":', "api_key_env"):
        assert marker not in text
    guide = (ROOT / "docs/guides/observed-model-comparison.md").read_text()
    section = guide.split("## 2026-12-22 Claude Opus 5.6", 1)[1].split("\n## ", 1)[0]
    assert "../data/model-comparison-2026-12-22-claude-opus-5-6.json" in section
    assert (
        f"| Anthropic | `claude-opus-5-6` | 8/8 | 8/8 | "
        f"{row['mean_latency_seconds']:.3f}s | ${row['estimated_cost_usd']:.6f} |"
    ) in section


def test_claude_sonnet_5_6_row_keeps_the_approved_bounds_and_settings():
    text = (
        ROOT / "docs/data/model-comparison-2026-12-22-claude-sonnet-5-6.json"
    ).read_text()
    data = json.loads(text)
    source = json.loads((ROOT / "examples/gpt-6.1-sol-comparison.json").read_text())
    case_hash = hashlib.sha256(
        json.dumps(source["prompts"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert data["approved_maximum_requests"] == 8
    assert (
        data["planned_maximum_token_estimate_usd"]
        <= data["approved_maximum_token_estimate_usd"]
        <= 0.4
    )
    assert data["method"]["case_source"] == "examples/gpt-6.1-sol-comparison.json"
    assert data["method"]["case_set_sha256"] == case_hash
    assert data["method"]["case_count"] == len(source["prompts"]) == 8
    (row,) = data["rows"]
    assert row["model"] == row["observed_model"] == "claude-sonnet-5-6"
    assert row["requests"] == 8 and row["retry_count"] == 0
    assert row["request"]["max_output_tokens"] == 1024
    assert row["request"]["retry"] == {"max_attempts": 1}
    assert row["valid"] + row["contract_failures"] == row["api_successful"]
    assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
    assert data["totals"]["known_cost_subtotal_usd"] == row["known_cost_subtotal_usd"]
    for marker in ("/home/", "scratch", '"response":', '"api_key":'):
        assert marker not in text
    guide = (ROOT / "docs/guides/observed-model-comparison.md").read_text()
    section = guide.split("## 2026-12-22 Claude Sonnet 5.6", 1)[1].split("\n## ", 1)[0]
    assert "../data/model-comparison-2026-12-22-claude-sonnet-5-6.json" in section
    assert (
        f"| Anthropic | `claude-sonnet-5-6` | 8/8 | 8/8 | "
        f"{row['mean_latency_seconds']:.3f}s | ${row['estimated_cost_usd']:.6f} |"
    ) in section


def test_mistral_5_rows_keep_the_approved_bounds_and_settings():
    base = json.loads((ROOT / "docs/data/model-comparison-2026-10-29.json").read_text())
    guide = (ROOT / "docs/guides/observed-model-comparison.md").read_text()
    section = guide.split("## 2026-12-19 Mistral 5 Flash and Mistral 5 Nano", 1)[1]
    section = section.split("\n## ", 1)[0]
    for model in ("flash", "nano"):
        name = f"model-comparison-2026-12-19-mistral-5-{model}.json"
        text = (ROOT / "docs/data" / name).read_text()
        data = json.loads(text)
        assert data["approved_maximum_requests"] == 8
        assert (
            data["planned_maximum_token_estimate_usd"]
            <= data["approved_maximum_token_estimate_usd"]
            <= 0.4
        )
        assert data["method"]["case_set_sha256"] == base["method"]["case_set_sha256"]
        (row,) = data["rows"]
        assert row["model"] == row["observed_model"] == f"mistral-5-{model}"
        assert row["requests"] == 8 and row["retry_count"] == 0
        assert row["request"] == {
            "max_output_tokens": 1024,
            "retry": {"max_attempts": 1},
        }
        assert row["valid"] + row["contract_failures"] == row["api_successful"]
        assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
        assert (
            data["totals"]["known_cost_subtotal_usd"] == row["known_cost_subtotal_usd"]
        )
        for marker in ("/home/", "scratch", '"response":', '"api_key":'):
            assert marker not in text
        assert f"../data/{name}" in section
        assert (
            f"| Mistral | `mistral-5-{model}` | 8/8 | 8/8 | "
            f"{row['mean_latency_seconds']:.3f}s | ${row['estimated_cost_usd']:.6f} |"
        ) in section


def test_flash_lite_row_keeps_the_approved_bounds_and_settings():
    data = json.loads(
        (ROOT / "docs/data/model-comparison-2026-11-11-flash-lite.json").read_text()
    )
    base = json.loads((ROOT / "docs/data/model-comparison-2026-10-29.json").read_text())
    assert data["approved_maximum_requests"] == 8
    assert (
        data["planned_maximum_token_estimate_usd"]
        <= data["approved_maximum_token_estimate_usd"]
        <= 0.015
    )
    assert data["method"]["case_set_sha256"] == base["method"]["case_set_sha256"]
    (row,) = data["rows"]
    assert row["model"] == "gemini-3.1-flash-lite" and row["requests"] == 8
    assert row["retry_count"] == 0 and row["request"] == base["rows"][9]["request"]
    assert row["valid"] + row["contract_failures"] == row["api_successful"]
    assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
    assert data["totals"]["known_cost_subtotal_usd"] == row["known_cost_subtotal_usd"]
    for marker in ("/home/", "scratch", '"response":', '"api_key":'):
        assert marker not in json.dumps(data)


def test_public_documentation_checks_work_without_private_planning_files(monkeypatch):
    read_text = Path.read_text

    def public_read(path, *args, **kwargs):
        if path in {ROOT / "docs/NORTH_STAR.md", ROOT / "docs/product/positioning.md"}:
            raise FileNotFoundError(
                "Private planning is absent in a contributor checkout"
            )
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", public_read)
    test_visitor_docs_stamp_json_evidence_and_release_scope_are_current()
    test_positioning_stays_local_and_decisions_and_reference_stay_public()


def test_measured_image_explains_contract_failures_api_errors_and_partial_cost():
    import importlib.util
    import xml.etree.ElementTree as ET

    spec = importlib.util.spec_from_file_location(
        "measured_image", ROOT / "scripts/render_measured_models.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    svg = ET.fromstring(module.render())
    ns = {"svg": "http://www.w3.org/2000/svg"}
    texts = list(svg.itertext())
    assert "Eight application checks across 38 models" in texts
    assert (
        "Small synthetic sample; passing does not establish overall model quality."
        in texts
    )
    assert "38 models · 8 requests each · as of 2026-12-22" in texts
    assert [g.get("data-group") for g in svg.findall("svg:g[@data-group]", ns)] == [
        "pass",
        "partial",
        "incomplete",
    ]
    rows = {
        row.get("data-model"): [
            "".join(cell.itertext()) for cell in row.findall("svg:text", ns)
        ]
        for row in svg.findall("svg:g[@data-model]", ns)
    }
    assert rows["Kimi K3.1 Pro"][1:] == [
        "3/3",
        "5 rate limits",
        "1.930s",
        "$0.001778 known",
    ]
    assert rows["GLM 5.3"][1:3] == ["7/8 · 1 wrong queue", "0"]
    assert rows["GLM 5.3 Flash"][1] == "7/8 · 1 fenced JSON"
    assert rows["GLM 5.3 FlashX"][1] == "8/8"
    assert rows["GPT-6.1 Terra"][1] == "8/8"
    assert rows["GPT-6.1 Terra"][4] == "$0.001218"
    assert svg.find("svg:desc", ns).text == (
        "38 models attempted on 8 checks: 35 passed 8/8, 2 passed 7/8, "
        "Kimi K3.1 Pro 3 responses and 5 rate limits. "
        "Small synthetic sample, not a ranking or production approval."
    )


def test_release_guides_describe_available_2_23_features():
    for relative in (
        "README.md",
        "docs/README.md",
        "docs/guides/native-providers.md",
        "docs/guides/current-snapshots.md",
        "docs/guides/native-chinese-models.md",
        "docs/guides/model-catalog.md",
    ):
        page = (ROOT / relative).read_text()
        assert "unpublished 2.23.0" not in page, relative
        assert "source build is unpublished" not in page, relative
        assert "candidate wheel" not in page, relative
    readme = (ROOT / "README.md").read_text()
    assert "\n## New\n" in readme and "## New in" not in readme
    assert "https://github.com/feronovak/llm-preflight/releases" in readme


def test_guide_lists_the_five_added_models_with_their_recorded_results():
    data = json.loads(
        (ROOT / "docs/data/model-comparison-2026-11-11-five-models.json").read_text()
    )
    base = json.loads((ROOT / "docs/data/model-comparison-2026-10-29.json").read_text())
    guide = (ROOT / "docs/guides/observed-model-comparison.md").read_text()
    assert [row["model"] for row in data["rows"]] == [
        "gemini-4-carbon",
        "MiniMax-M3",
        "mistral-large-4",
        "qwen3.8-flash",
        "claude-mythos-5-2",
    ]
    assert data["approved_maximum_requests"] == 40
    assert (
        data["planned_maximum_token_estimate_usd"]
        <= data["approved_maximum_token_estimate_usd"]
        <= 1.0
    )
    assert data["method"]["case_set_sha256"] == base["method"]["case_set_sha256"]
    for row in data["rows"]:
        assert f"`{row['model']}`" in guide
        assert row["requests"] == 8 and row["retry_count"] == 0
        assert row["valid"] + row["contract_failures"] == row["api_successful"]
        assert row["api_successful"] + row["api_failures"] == 8
        assert row["request"]["max_output_tokens"] == 1024
        assert row["request"]["retry"]["max_attempts"] == 1
        assert row["observed_on"] == "2026-11-11"
        assert re.fullmatch(r"[0-9a-f]{64}", row["result_sha256"])
    for field in ("requests", "api_successful", "api_failures", "valid"):
        assert data["totals"][field] == sum(row[field] for row in data["rows"])
    assert "38 measured models" in guide
    serialized = json.dumps(data)
    for marker in ("/home/", "scratch", '"response":', '"api_key":', "req_01"):
        assert marker not in serialized


def test_carbon_and_argon_share_token_counts_but_are_separate_measurements():
    # Same eight prompts, same tokenizer family and short labels as output:
    # identical usage is expected, while the runs themselves must stay distinct.
    carbon = json.loads(
        (ROOT / "docs/data/model-comparison-2026-11-11-five-models.json").read_text()
    )["rows"][0]
    argon = next(
        row
        for row in json.loads(
            (ROOT / "docs/data/model-comparison-2026-10-29.json").read_text()
        )["rows"]
        if row["model"] == "gemini-4-argon"
    )
    assert (carbon["model"], argon["model"]) == ("gemini-4-carbon", "gemini-4-argon")
    for field in ("input_tokens", "output_tokens", "estimated_cost_usd"):
        assert carbon[field] == argon[field]
    for field in (
        "observed_on",
        "mean_latency_seconds",
        "latency_p95_seconds",
        "config_sha256",
        "result_sha256",
    ):
        assert carbon[field] != argon[field], field
    assert carbon["observed_model"] == carbon["model"]
    assert argon["observed_model"] == argon["model"]


def test_retirements_guide_dates_match_the_snapshot():
    from datetime import date, timedelta

    from llm_preflight.retirements import DEFAULT_MAX_AGE_DAYS, PUBLIC_RETIREMENTS

    page = (ROOT / "docs/guides/retirements.md").read_text()
    reviewed = {row["as_of"] for row in PUBLIC_RETIREMENTS.values()}
    stale = {
        (
            date.fromisoformat(row["as_of"]) + timedelta(days=DEFAULT_MAX_AGE_DAYS + 1)
        ).isoformat()
        for row in PUBLIC_RETIREMENTS.values()
        if row["status"] != "retired"
    }
    day_re = r"\s+\**(\d{4}-\d{2}-\d{2})"
    for phrase, allowed in (
        ("rechecked on", reviewed),
        ("reviewed on", reviewed),
        ("stale on", stale),
        ("become stale on", stale),
    ):
        for day in re.findall(phrase + day_re, page):
            assert day in allowed, (phrase, day)
    paragraph = next(p for p in page.split("\n\n") if "rechecked on" in p)
    assert set(re.findall(r"\d{4}-\d{2}-\d{2}", paragraph)) == reviewed | stale
    assert re.search("rechecked on" + day_re, page)
    assert re.search("stale on" + day_re, page)


def _help_flags(argv, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv, "--help"])
    from llm_preflight.cli import main

    try:
        main()
    except SystemExit:
        pass
    # argparse wraps a long flag name inside a help sentence at its hyphen.
    text = re.sub(r"-\n\s+", "-", capsys.readouterr().out)
    return set(re.findall(r"(?<![\w-])--[a-z][a-z0-9-]*", text))


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["init"],
        ["pricing-refresh"],
        ["catalog", "init"],
        ["catalog", "probe"],
        ["catalog", "refresh"],
        ["catalog", "prepare"],
        ["catalog", "test"],
        ["watch-new"],
        ["approve-model"],
        ["models", "approve"],
        ["models", "remove"],
        ["migrate"],
        ["retirement-pr"],
        ["attest"],
        ["verify"],
        ["gate"],
        ["report"],
    ],
)
def test_cli_reference_documents_every_help_flag(argv, monkeypatch, capsys):
    page = (ROOT / "docs/reference/cli.md").read_text()

    for flag in sorted(_help_flags(argv, monkeypatch, capsys) - {"--help"}):
        assert re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", page), (argv, flag)


def test_cli_reference_documents_the_mcp_subcommand_flags(capsys):
    from llm_preflight import mcp

    with pytest.raises(SystemExit):
        mcp.main(["--help"])
    flags = set(re.findall(r"(?<![\w-])--[a-z][a-z0-9-]*", capsys.readouterr().out))
    page = (ROOT / "docs/reference/cli.md").read_text()

    assert "--workspace" in flags
    for flag in sorted(flags - {"--help"}):
        assert re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", page), flag


def test_action_doc_names_key_variables_for_doctor():
    page = (ROOT / "docs/automation/github-action.md").read_text()

    assert "needs no secret" not in page
    assert "key variable" in page and "non-mock" in page


def test_decision_doc_names_require_current_pricing():
    page = (ROOT / "docs/reference/decision.md").read_text()

    assert "require_current_pricing" in page


def _published_version():
    match = re.search(r'default: "(\d+\.\d+\.\d+)"', (ROOT / "action.yml").read_text())
    assert match
    return match.group(1)


@pytest.mark.parametrize(
    ("page", "pin"),
    [
        ("docs/automation/mcp.md", '"--from", "llm-preflight=={v}"'),
        (
            "docs/getting-started/project-integration.md",
            'python -m pip install "llm-preflight=={v}"',
        ),
        ("docs/guides/native-providers.md", 'Set `package-version: "{v}"`'),
    ],
)
def test_pages_pin_the_current_published_version(page, pin):
    version = _published_version()

    assert pin.format(v=version) in (ROOT / page).read_text()


def test_canary_template_permissions_pinned_and_no_repo_write():
    text = (ROOT / "examples/github-actions/canary.yml").read_text()
    permissions = text.split("\npermissions:\n", 1)[1].split("\n\n", 1)[0]

    assert sorted(line.strip() for line in permissions.splitlines()) == [
        "actions: read",
        "contents: read",
        "issues: write",
    ]
    assert text.count("\npermissions:") == 1
    uses = re.findall(r"uses: (\S+)", text)
    assert uses
    for reference in uses:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", reference), reference
    for write in ("git push", "git commit", "gh pr ", "contents: write"):
        assert write not in text
    assert "retention-days: 90" in text
    restore = text.split("Restore the previous ledger", 1)[1].split("- name:", 1)[0]
    assert "unzip -l previous.zip" in restore
    assert "cron:" in text and "start_ledger:" in text
    assert "group: llm-preflight-canary" in text
    assert "llm-preflight-canary" in text.split("gh issue create", 1)[1]


def test_canary_template_pins_the_first_release_with_canary_or_later():
    first = "2.27.0"
    published = _published_version()
    version = max(first, published, key=lambda v: tuple(map(int, v.split("."))))
    text = (ROOT / "examples/github-actions/canary.yml").read_text()
    guide = (ROOT / "docs/guides/canary.md").read_text()

    assert f'python -m pip install "llm-preflight=={version}"' in text
    assert re.findall(r"llm-preflight==([\d.]+)", text) == [version]
    assert "need llm-preflight 2.27.0 or later" in " ".join(guide.split())
    assert "MCP server and the plugin have no canary" in " ".join(guide.split())
    assert "docs/guides/canary.md" in (
        ROOT / "docs/automation/github-action.md"
    ).read_text().replace("../guides/canary.md", "docs/guides/canary.md")


def test_release_docs_describe_the_registry_publish():
    page = " ".join((ROOT / "docs/development/releases.md").read_text().split())
    contributing = (ROOT / "CONTRIBUTING.md").read_text()

    assert "mcp-publisher login github-oidc" in page
    assert "**Re-run failed jobs**" in page
    assert "a pin PR changes nothing under `.github/`" in page
    assert "docs/development/releases.md" in contributing


def test_readme_and_docs_home_lead_to_the_claude_code_plugin():
    readme = (ROOT / "README.md").read_text()
    guide = (ROOT / "docs/automation/claude-code-plugin.md").read_text()

    for command in (
        "claude plugin marketplace add feronovak/llm-preflight",
        "claude plugin install llm-preflight@llm-preflight",
    ):
        assert command in readme
        assert command in guide
    assert "docs/automation/claude-code-plugin.md" in readme
    index = (ROOT / "docs/index.md").read_text()
    assert "](automation/claude-code-plugin.md)" in index


def test_docs_index_links_canary_and_draft_contract_guides():
    index = (ROOT / "docs/index.md").read_text()

    assert "](guides/canary.md)" in index
    assert "](guides/draft-contract.md)" in index


def test_draft_contract_run_section_is_installed_package_safe():
    draft = (ROOT / "docs/guides/draft-contract.md").read_text()
    run_section = draft.split("## Run it")[1].split("## Which model")[0]

    assert "source checkout" in run_section
    assert "llm-preflight draft-contract path/to/your/code" in run_section


def test_every_doc_as_of_stamp_is_at_least_the_current_minor_version():
    package_version = re.search(
        r'^version = "(\d+)\.(\d+)\.\d+"',
        (ROOT / "pyproject.toml").read_text(),
        re.MULTILINE,
    )
    assert package_version
    current = tuple(int(part) for part in package_version.groups())
    stamp = re.compile(r"\*\*As of:\*\* v(\d+)\.(\d+)\.\d+")

    stale = []
    for page in [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]:
        found = stamp.search(page.read_text())
        if found and tuple(int(part) for part in found.groups()) < current:
            stale.append(
                f"{page.relative_to(ROOT)}: v{found.group(1)}.{found.group(2)}"
            )

    assert not stale, stale


def test_docs_name_the_meta_provider_in_the_lists_it_belongs_to():
    cli_reference = (ROOT / "docs/reference/cli.md").read_text()
    results = (ROOT / "docs/reference/results.md").read_text()
    providers = (ROOT / "docs/guides/native-providers.md").read_text()

    assert "`minimax`, `mistral`, `meta`, `cohere`; not `zai`" in cli_reference
    assert "MiniMax, Mistral, Meta, Foundry, Bedrock" in results
    assert "The `meta` provider needs 2.29.0 or later." in providers


def test_integration_guide_says_a_failed_reply_keeps_a_preview():
    guide = (ROOT / "docs/getting-started/project-integration.md").read_text()
    evidence = " ".join(
        guide.split("## 3. Save evidence", 1)[1].split("```", 1)[0].split()
    )

    assert "`response_preview` of up to 240 characters" in evidence


def test_pricing_guide_states_the_openai_service_tier_limit():
    guide = (ROOT / "docs/guides/pricing-and-safety.md").read_text()
    excluded = guide.split("Estimates still exclude", 1)[1].split("\n```", 1)[0]
    excluded = " ".join(excluded.split())

    assert (
        "every OpenAI model with a bundled price refuse a non-standard "
        "`service_tier` before any request" in excluded
    )
    assert "Other OpenAI models accept it" not in excluded
    assert "tier named in the response is not read" in excluded


def test_native_providers_names_the_current_deepseek_flash_snapshot():
    page = (ROOT / "docs/guides/native-providers.md").read_text()

    assert "V4.1-Flash-1214" in page
    assert "Flash-1017" not in page


@pytest.mark.parametrize(
    "surface",
    [
        "safe-workflow",
        "initialize",
        "audit-notes",
        "plugins/llm-preflight/skills/llm-preflight/SKILL.md",
        "docs/automation/mcp.md",
        "docs/automation/coding-agents.md",
        "docs/automation/agent-validation.md",
    ],
)
def test_agent_guidance_says_a_models_data_file_can_decide_a_verdict(surface):
    from llm_preflight import mcp, source_audit

    if surface == "safe-workflow":
        text = mcp.SAFE_WORKFLOW
    elif surface == "initialize":
        request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        text = mcp._response(request, ROOT)["result"]["instructions"]
    elif surface == "audit-notes":
        text = " ".join(source_audit._NOTES)
    else:
        text = (ROOT / surface).read_text()
    words = " ".join(text.split())

    assert "models data file" in words
    for name in ("`models_data`", "`bundled_status`", "`retired` or `retiring`"):
        assert name in words


def test_changelog_names_the_call_site_limits_in_2_34_1():
    changelog = (ROOT / "CHANGELOG.md").read_text()
    section = changelog.split("## 2.34.1 - ")[1].split("\n## ")[0]
    known = " ".join(section.split("### Known issues")[1].split())

    for text in (
        "`budget_tokens` not below `max_tokens`",
        "`output_config.format`",
        "`client.messages.create(**params)`",
        "`app.MODEL = ...`",
        "a backtick or a pipe in a file path",
        "2027-01-15",
        "not verified on a real runner",
    ):
        assert text in known


def test_retirements_guide_states_the_call_site_limits():
    guide = " ".join((ROOT / "docs/guides/retirements.md").read_text().split())

    for text in (
        "`budget_tokens` not below `max_tokens`",
        "`output_config.format`",
        "`app.MODEL = ...`",
        "such as `[block]`, gets no finding",
    ):
        assert text in guide


def test_changelog_says_the_cross_file_false_failure_was_new_in_2_34_1():
    changelog = (ROOT / "CHANGELOG.md").read_text()
    section = changelog.split("## 2.34.1 - ")[1].split("\n## ")[0]

    assert "- New in 2.34.1: the call-site check does not see" in section


@pytest.mark.parametrize(
    "page", ["CHANGELOG.md", "README.md", "docs/reference/configuration-schema.md"]
)
def test_refused_with_names_the_version_that_reads_it(page):
    words = " ".join((ROOT / page).read_text().split())

    assert "2.34.1 or later; 2.34.0 refuses the file" in words


def test_retirements_guide_says_what_other_files_are_read_for():
    guide = " ".join((ROOT / "docs/guides/retirements.md").read_text().split())

    for text in (
        "Each call is read from its own file.",
        'setattr(app, "MODEL", ...)',
        "`app.__dict__`",
        "`__import__`",
        "`monkeypatch.setattr` and `mock.patch` are not counted",
        "in any scanned file",
    ):
        assert text in guide
    assert "one file at a time" not in guide


def test_retirements_guide_names_the_indirect_changes_that_are_not_seen():
    guide = " ".join((ROOT / "docs/guides/retirements.md").read_text().split())

    assert "a module reached through `__import__`, a loop, a second alias" in guide


def test_the_guide_and_changelog_say_an_import_can_drop_more_than_one_file():
    for page in ("docs/guides/retirements.md", "CHANGELOG.md"):
        words = " ".join((ROOT / page).read_text().split())
        assert "can mean more than one scanned file" in words, page


def test_retirements_guide_gives_unseen_changes_as_examples():
    guide = " ".join((ROOT / "docs/guides/retirements.md").read_text().split())

    for text in (
        "for example",
        "`self.cfg = app`",
        "`a, b = app, 1`",
        "`getattr(app, ",
    ):
        assert text in guide


def test_the_retirements_guide_states_what_the_scan_reads(tmp_path):
    from llm_preflight.source_audit import audit_source_text

    guide = " ".join((ROOT / "docs/guides/retirements.md").read_text().split())

    def names(line):
        report = audit_source_text(tmp_path / "c.yaml", f"{line}\n", date(2026, 12, 24))
        return [item["model"] for item in report["references"]]

    listed = re.search(r"word that marks a secret \((.*?) and the like\)", guide)
    words = re.findall(r"`(\w+)`", listed.group(1))
    assert words
    for word in words:
        assert names(f"model_{word}: zz-1") == [], word
    assert "`DBPASS_MODEL` and `bypass_model` do name one" in guide
    assert names("DBPASS_MODEL: zz-1") == names("bypass_model: zz-1") == [None]
    for quoted in (
        'model: "claude-3-haiku@20240307"',
        "default_model: claude-3-haiku@20240307",
    ):
        assert names(quoted) == [None]
    assert "reported whole" not in guide
