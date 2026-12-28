import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from llm_preflight import __version__, cli
from llm_preflight.commands import common
from llm_preflight.config import load_config
from llm_preflight.runner import run_benchmark


def test_package_version_is_consistent():
    pyproject = Path("pyproject.toml").read_text()
    assert f'\nversion = "{__version__}"\n' in pyproject
    server = json.loads(Path("server.json").read_text())
    assert server["version"] == __version__
    assert {package["version"] for package in server["packages"]} == {__version__}
    plugin = json.loads(
        Path("plugins/llm-preflight/.codex-plugin/plugin.json").read_text()
    )
    assert plugin["version"] == __version__
    claude = json.loads(
        Path("plugins/llm-preflight/.claude-plugin/plugin.json").read_text()
    )
    assert claude["version"] == __version__


STAMPED_FILES = (
    "llm_preflight/__init__.py",
    "pyproject.toml",
    "server.json",
    "plugins/llm-preflight/.codex-plugin/plugin.json",
    "plugins/llm-preflight/.claude-plugin/plugin.json",
)


def _stamp_copy(root):
    """The stamp command and the files it writes, copied under `root`."""
    for name in ("scripts/stamp_version.py", *STAMPED_FILES):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(name, root / name)
    return {name: (root / name).read_text() for name in STAMPED_FILES}


def _stamp(root, *arguments):
    return subprocess.run(
        [sys.executable, str(root / "scripts/stamp_version.py"), *arguments],
        capture_output=True,
        text=True,
        check=False,
    )


def test_stamp_writes_every_version_file(tmp_path):
    before = _stamp_copy(tmp_path)

    completed = _stamp(tmp_path, "98.76.54")

    assert completed.returncode == 0, completed.stderr
    for name, text in before.items():
        # Quoted: a bare 3.0.0 is also part of the `setuptools==83.0.0` pin.
        quoted = f'"{__version__}"'
        assert quoted in text
        stamped = (tmp_path / name).read_text()
        assert stamped == text.replace(quoted, '"98.76.54"'), name


@pytest.mark.parametrize(
    "arguments",
    [(), ("",), ("1.2",), ("v1.2.3",), ("1.2.3rc1",), ("1.2.3\n",), ("1.2.\u0663",)],
)
def test_stamp_refuses_anything_but_one_x_y_z(tmp_path, arguments):
    before = _stamp_copy(tmp_path)

    completed = _stamp(tmp_path, *arguments)

    assert completed.returncode == 2
    assert "X.Y.Z" in completed.stderr
    assert {name: (tmp_path / name).read_text() for name in before} == before


def test_stamp_writes_nothing_when_one_file_has_no_version_line(tmp_path):
    before = _stamp_copy(tmp_path)
    name = STAMPED_FILES[-1]
    before[name] = before[name].replace('"version"', '"release"')
    (tmp_path / name).write_text(before[name])

    completed = _stamp(tmp_path, "98.76.54")

    assert completed.returncode == 1
    assert name in completed.stderr
    assert {name: (tmp_path / name).read_text() for name in before} == before


def test_shipped_image_to_text_examples_reference_a_real_local_fixture():
    fixture = Path("examples/vision/order-4821.png")
    assert fixture.is_file()

    for path in (
        Path("examples/vision/qwen-vl-model-studio.json"),
        Path("examples/vision/gemini-image-to-text.json"),
    ):
        config = load_config(path)
        image = config["request"]["input_images"][0]

        assert image["source"] == "path"
        assert image["path"] == "order-4821.png"
        assert image["sha256"]
        assert config["validation"]["contains"] == "ORDER-4821"


def test_source_distribution_includes_image_to_text_fixture():
    manifest = Path("MANIFEST.in").read_text()

    assert "recursive-include examples/vision *.png" in manifest
    assert "recursive-include examples/reports *.md" in manifest

    for fixture in (
        "schema-baseline.json",
        "schema-break.json",
        "cheaper-candidate-fails.json",
        "latency-cost-change.json",
    ):
        assert (Path("examples/reports") / fixture).is_file()


def test_llm_preflight_is_the_only_console_command(monkeypatch):
    monkeypatch.setattr("sys.argv", ["llm-preflight"])
    assert common.display_command() == "llm-preflight"

    pyproject = Path("pyproject.toml").read_text()
    assert 'name = "llm-preflight"' in pyproject
    assert 'llm-preflight = "llm_preflight.__main__:main"' in pyproject
    assert 'llm-preflight-mcp = "llm_preflight.mcp:main"' in pyproject
    assert "llm-bench" not in pyproject
    assert "llm_bench" not in pyproject


def test_preflight_has_a_public_python_module_entry_point():
    from llm_preflight.__main__ import main

    assert main is cli.main


def test_build_backend_is_pinned_for_reproducible_release_artifacts():
    pyproject = Path("pyproject.toml").read_text()

    assert 'requires = ["setuptools==83.0.0"]' in pyproject
    assert 'build-backend = "setuptools.build_meta"' in pyproject


def test_project_metadata_exposes_classifiers_and_public_project_urls():
    metadata = Path("pyproject.toml").read_text()
    project = metadata.split("[tool.setuptools.package-data]", 1)[0]
    package_data = metadata.split("[tool.setuptools.package-data]", 1)[1]

    assert "classifiers = [" in project
    assert '"Development Status :: 4 - Beta"' in project
    for url in (
        "https://github.com/feronovak/llm-preflight",
        "https://github.com/feronovak/llm-preflight/tree/main/docs",
        "https://github.com/feronovak/llm-preflight/issues",
        "https://github.com/feronovak/llm-preflight/blob/main/CHANGELOG.md",
    ):
        assert url in project
    assert "classifiers" not in package_data


def _workflow(name):
    return Path(f".github/workflows/{name}").read_text()


def test_ci_and_release_workflows_install_committed_tool_locks():
    ci = "python -m pip install --require-hashes --requirement requirements/ci.lock"
    editable = "python -m pip install --no-deps --no-build-isolation -e ."

    assert ci in _workflow("tests.yml")
    assert editable in _workflow("tests.yml")
    assert ci in _workflow("release-freshness.yml")
    assert (
        "python -m pip install --require-hashes --requirement requirements/release.lock"
        in _workflow("release.yml")
    )
    assert 'test "${status}" -eq 3' in _workflow("testpypi.yml")


def test_every_workflow_pip_install_is_hash_locked_or_the_published_check():
    allowed = ("--require-hashes", "--no-deps --no-build-isolation -e .")
    for path in sorted(Path(".github/workflows").glob("*.yml")):
        for line in path.read_text().splitlines():
            if "pip install" not in line or line.strip().startswith("#"):
                continue
            if path.name == "testpypi.yml" and "testpypi-venv" in line:
                continue
            assert any(item in line for item in allowed), (path.name, line)


def test_testpypi_build_installs_from_both_locks():
    workflow = _workflow("testpypi.yml")

    assert ".[dev,audit,release]" not in workflow
    assert (
        "--require-hashes --requirement requirements/ci.lock"
        " --requirement requirements/release.lock"
    ) in workflow


def test_published_builds_use_the_locked_backend():
    for name in ("release.yml", "testpypi.yml"):
        workflow = _workflow(name)
        assert "python -m build --no-isolation" in workflow
        assert "python -m build\n" not in workflow


LOCKS = ("requirements/ci.lock", "requirements/release.lock")


def _lock_requirements(path):
    text = Path(path).read_text().replace(" \\\n", " ")
    return [
        line for line in text.splitlines() if line.strip() and not line.startswith("#")
    ]


def test_tool_locks_hash_every_pin():
    pin = re.compile(r"^[\w.-]+==[\w.!+-]+( +--hash=sha256:[0-9a-f]{64})+$")
    for path in LOCKS:
        header = Path(path).read_text().split("\n\n", 1)[0]
        assert "2.2.0" not in header
        assert "scripts/lock_hashes.py" in header
        pins = _lock_requirements(path)
        assert pins
        for line in pins:
            assert pin.match(line.rstrip()), line


def test_lock_setuptools_matches_build_system():
    pyproject = Path("pyproject.toml").read_text()
    pinned = re.search(r'requires = \["(setuptools==[^"]+)"\]', pyproject).group(1)
    for path in LOCKS:
        names = [line.split(" ", 1)[0] for line in _lock_requirements(path)]
        assert pinned in names, path


def test_package_declares_the_pep_561_type_marker():
    pyproject = Path("pyproject.toml").read_text()

    assert Path("llm_preflight/py.typed").is_file()
    assert Path("llm_preflight/py.typed").read_bytes() == b""
    assert "[tool.setuptools.package-data]" in pyproject
    assert 'llm_preflight = ["py.typed", "data/models.json"]' in pyproject


def test_package_data_declared_in_pyproject_and_manifest():
    assert Path("llm_preflight/data/models.json").is_file()
    assert (
        'llm_preflight = ["py.typed", "data/models.json"]'
        in Path("pyproject.toml").read_text()
    )
    manifest = Path("MANIFEST.in").read_text().splitlines()
    assert "include llm_preflight/data/models.json" in manifest


def test_example_does_not_present_unknown_model_pricing_as_free():
    example = Path("benchmark.example.json").read_text()

    assert '"input_cost_per_million": 0' not in example
    assert '"output_cost_per_million": 0' not in example


def test_cross_provider_example_is_a_currently_priced_smoke_plan(snapshot_review_day):
    from llm_preflight.pricing import pricing_coverage_report, resolve_pricing

    example = json.loads(Path("examples/cross-provider-run.json").read_text())
    report = pricing_coverage_report(
        resolve_pricing(example["models"])["models"],
        require_current_pricing=True,
    )

    assert example["require_current_pricing"] is True
    assert report["enforcement_ok"] is True


def test_current_comparison_examples_include_priced_gpt_6_1_sol(snapshot_review_day):
    from llm_preflight.pricing import pricing_coverage_report, resolve_pricing

    for path in (
        Path("examples/frontier-candidates.json"),
        Path("examples/flagship-comparison.json"),
        Path("examples/cross-provider-run.json"),
    ):
        config = load_config(path)
        assert any(m["model"] == "gpt-6.1-sol" for m in config["models"]), path
        assert pricing_coverage_report(
            resolve_pricing(config["models"])["models"],
            require_current_pricing=True,
        )["enforcement_ok"], path


def test_gpt_6_1_comparison_reproduces_eight_cases_with_bounded_spend(
    snapshot_review_day,
):
    from llm_preflight.plan import check_budget

    config = load_config(Path("examples/gpt-6.1-sol-comparison.json"))
    budget = check_budget(config)

    assert config["models"] == [
        {"provider": "openai", "model": "gpt-6.1-sol", "adapter": "openai_responses"}
    ]
    assert len(config["prompts"]) == 8
    assert budget["requests"] == budget["possible_requests"] == 16
    assert budget["maximum_estimated_cost_usd"] < 0.10
    # Budget every input token as a cache write, rather than assuming an
    # uncached input rate when the provider can charge a write premium.
    assert budget["maximum_estimated_cost_usd"] == pytest.approx(0.09457)


def test_anthropic_5_5_examples_preserve_cases_and_bound_full_and_smoke_runs(
    snapshot_review_day,
):
    from llm_preflight.config import apply_smoke_mode
    from llm_preflight.plan import check_budget

    comparison = load_config(Path("examples/anthropic-5.5-comparison.json"))
    checks = load_config(Path("examples/anthropic-5.5-checks.json"))
    baseline = load_config(Path("examples/gpt-6.1-sol-comparison.json"))
    smoke = apply_smoke_mode({**checks, "profiles": "agent-smoke"})

    assert comparison["prompts"] == baseline["prompts"]
    assert comparison["profiles"].split(",") == [
        prompt["name"] for prompt in comparison["prompts"]
    ]
    assert checks["profiles"] == "all"
    for config, requests in ((comparison, 32), (checks, 106), (smoke, 12)):
        assert {model["model"] for model in config["models"]} == {
            "claude-haiku-5-5",
            "claude-sonnet-5-5",
        }
        budget = check_budget(config)
        assert budget["requests"] == budget["possible_requests"] == requests
        assert budget["maximum_estimated_cost_usd"] <= config["max_estimated_cost_usd"]
        assert config["warmups"] == 0
        assert config["request"]["retry"]["max_attempts"] == 1


def test_frontier_candidates_include_current_flagships_and_are_priced(
    snapshot_review_day,
):
    from collections import Counter

    from llm_preflight.pricing import pricing_coverage_report, resolve_pricing

    candidates = [
        model
        for name in ("frontier-candidates", "xai-candidates")
        for model in json.loads(Path(f"examples/{name}.json").read_text())["models"]
    ]
    report = pricing_coverage_report(
        resolve_pricing(candidates)["models"],
        require_current_pricing=True,
    )
    by_provider = Counter(model["provider"] for model in candidates)
    ids = {model["model"] for model in candidates}

    assert by_provider["openai"] >= 3
    assert by_provider["anthropic"] >= 3
    assert by_provider["gemini"] >= 3
    assert by_provider["xai"] >= 3
    assert by_provider["deepseek"] >= 2
    assert by_provider["qwen"] >= 3
    assert ids >= {
        "gpt-6-astra",
        "gpt-6.1-sol",
        "gpt-6-sol",
        "gpt-6-luna",
        "claude-fable-5-1",
        "claude-opus-5-5",
        "claude-sonnet-5",
        "claude-sonnet-5-5",
        "gemini-3.8-flash",
        "gemini-3.1-pro-preview",
        "gemini-3.6-flash",
        "grok-4.7",
        "grok-4.6",
        "grok-4.3",
        "deepseek-flash",
        "deepseek-v4-pro",
        "qwen3.8-max",
        "qwen3.8-flash",
        "qwen3.7-plus",
    }
    assert "gemini-4" not in ids
    assert report["enforcement_ok"] is True


def test_glm_5_3_examples_have_native_route_current_prices_and_bounded_comparison(
    snapshot_review_day,
):
    from llm_preflight.plan import check_budget
    from llm_preflight.pricing import pricing_coverage_report, resolve_pricing

    for name in (
        "frontier-candidates",
        "flagship-comparison",
        "cross-provider-run",
        "glm-5.3-comparison",
    ):
        config = load_config(Path(f"examples/{name}.json"))
        assert any(
            m["provider"] == "zai" and m["model"] == "glm-5.3" for m in config["models"]
        )
        assert pricing_coverage_report(
            resolve_pricing(config["models"])["models"], require_current_pricing=True
        )["enforcement_ok"]
        if name == "glm-5.3-comparison":
            budget = check_budget(config)
            assert len(config["prompts"]) == 8
            assert budget["requests"] == budget["possible_requests"] == 16
            assert budget["maximum_estimated_cost_usd"] == pytest.approx(0.0437112)
            assert (
                config["request"]["provider_options"]["zai"]["reasoning_effort"]
                == "low"
            )


def test_glm_routed_comparison_pins_the_observed_host_and_bounds_requests(
    snapshot_review_day,
):
    from llm_preflight.plan import check_budget

    config = load_config(Path("examples/glm-5.3-openrouter-comparison.json"))
    model = config["models"][0]
    options = config["request"]["provider_options"]["openrouter"]
    assert (model["provider"], model["model"]) == ("openrouter", "z-ai/glm-5.3")
    assert options["provider"] == {"only": ["relace"], "allow_fallbacks": False}
    assert options["reasoning"] == {"effort": "low"}
    budget = check_budget(config)
    assert budget["requests"] == budget["possible_requests"] == 16
    assert budget["maximum_estimated_cost_usd"] == pytest.approx(0.011264766)
    assert config["max_estimated_cost_usd"] == 0.1
    assert model["pricing_metadata"]["source_url"] == (
        "https://openrouter.ai/api/v1/models/z-ai/glm-5.3/endpoints"
    )
    assert model["pricing_metadata"]["as_of"] == "2026-12-22"
    assert (
        model["input_cost_per_million"],
        model["cached_input_cost_per_million"],
        model["output_cost_per_million"],
    ) == (0.0698, 0.0703, 1.32)


def test_custom_contract_examples_are_parseable_and_documented():
    examples = (
        "examples/custom-contracts/ticket-extraction.json",
        "examples/custom-contracts/intent-routing.json",
        "examples/custom-contracts/content-rule.json",
    )

    for example in examples:
        config = json.loads(Path(example).read_text())
        assert config["prompts"]
        assert config["models"][0]["provider"] == "mock"
        assert (
            run_benchmark(config)["models"][0]["profiles"][0]["summary"]["failed"] == 0
        )

    tutorial = Path("docs/guides/output-contracts.md").read_text()
    for example in examples:
        assert example in tutorial


def test_public_docs_give_beginner_and_scripted_users_clear_starting_paths():
    readme = Path("README.md").read_text()
    getting_started = Path("docs/getting-started/safe-demo.md").read_text()

    assert "## Choose your path" in readme
    for destination in (
        "docs/getting-started/safe-demo.md",
        "docs/automation/ci.md",
    ):
        assert destination in readme
    model_change = Path("docs/guides/model-change.md").read_text()
    assert "docs/guides/output-contracts.md" in model_change
    assert "## Change a model safely" in model_change
    assert "--migration-check" in model_change
    assert "--migration-check" in getting_started
    assert "docs/guides/model-change.md#common-jobs" in readme
    assert "## Choose your next path" in getting_started
    assert "custom contract test" in getting_started
    assert "CI and JSON output" in getting_started


def test_public_markdown_links_resolve_locally():
    markdown_files = (Path("README.md"), *Path("docs").rglob("*.md"))
    link_pattern = re.compile(r"(?<!!)\[[^]]+\]\(([^)]+)\)")

    for document in markdown_files:
        for target in link_pattern.findall(document.read_text()):
            path = target.split("#", 1)[0]
            if not path or "://" in path or path.startswith("mailto:"):
                continue
            assert (document.parent / path).resolve().is_file(), (
                f"{document}: missing local documentation target {target}"
            )


def test_release_targets_only_current_version_artifacts():
    makefile = Path("Makefile").read_text()

    assert (
        'VERSION := $(shell python3 -c "from llm_preflight import __version__; print(__version__)")'
        in makefile
    )
    assert "DIST_FILES := dist/llm_preflight-$(VERSION)*" in makefile
    assert "python3 -m twine check $(DIST_FILES)" in makefile
    assert "python3 -m twine upload --repository testpypi $(DIST_FILES)" in makefile
    assert "llm_bench" not in makefile


def test_source_distribution_manifest_keeps_only_public_release_material():
    manifest = Path("MANIFEST.in").read_text()

    for included in (
        "include CHANGELOG.md",
        "include LICENSE",
        "include README.md",
        "include SECURITY.md",
        "recursive-include examples *.json",
        "recursive-include examples/reports *.md",
    ):
        assert included in manifest

    for internal_path in (
        "AGENTS.md",
        "CONTRIBUTING.md",
        "LAUNCH.md",
        "Makefile",
        "RELEASING.md",
        "server.json",
        "docs",
        "plugins",
    ):
        assert f"include {internal_path}" not in manifest

    for excluded in (
        "exclude AGENTS.md",
        "exclude CONTRIBUTING.md",
        "exclude server.json",
        "prune docs",
        "prune plugins",
        "prune .claude-plugin",
    ):
        assert excluded in manifest
    assert "legacy-pypi-shim" not in manifest


def test_starter_workflow_baseline_step_accepts_an_inconclusive_comparison():
    workflow = Path("examples/github-actions/preflight.yml").read_text()
    step = workflow.split("- name: Compare a baseline")[1].split("- name:")[0]

    assert 'test "$status" -eq 0 || test "$status" -eq 3\n' in step


def test_first_run_starters_and_github_workflow_are_safe_and_documented():
    mock = json.loads(Path("examples/starter/mock-benchmark.json").read_text())
    assert mock["models"][0]["provider"] == "mock"
    assert mock["models"][0]["response"] == "ok"
    assert run_benchmark(mock)["models"][0]["summary"]["failed"] == 0

    workflow = Path("examples/github-actions/preflight.yml").read_text()
    for required in (
        "pull_request:",
        "workflow_dispatch:",
        "contents: read",
        "actions/checkout@",
        "actions/setup-python@",
        "actions/upload-artifact@",
        "if: always()",
        "retention-days:",
        # The starter must install the latest published package, not an
        # unreleased source version under development.
        "llm-preflight==2.34.1",
        "--doctor --json",
        "--pricing-check",
        "--smoke --dry-run --json",
        "--no-save",
        'test "$status" -eq 3',
    ):
        assert required in workflow
    assert "pull_request_target" not in workflow
    assert "contents: write" not in workflow
    assert "${{ secrets." not in workflow

    getting_started = Path("docs/getting-started/safe-demo.md").read_text()
    ci = Path("docs/automation/ci.md").read_text()
    readme = Path("README.md").read_text()
    assert "llm-preflight init" in getting_started
    assert "examples/github-actions/preflight.yml" in ci
    assert "## CLI, CI, and MCP" in readme
    assert "## Safety boundary" in readme
    assert "## Common jobs" in Path("docs/guides/model-change.md").read_text()
    assert "docs/guides/model-change.md#common-jobs" in readme
    assert (
        "Release notes for every version are in the [changelog]"
        "(https://github.com/feronovak/llm-preflight/blob/main/CHANGELOG.md)." in readme
    )
    assert "## Next release" not in readme


def test_pypi_trusted_publisher_isolated_to_release_workflow():
    workflow = Path(".github/workflows/release.yml").read_text()

    assert "types: [published]" in workflow
    assert "id-token: write" in workflow
    assert "actions/upload-artifact" in workflow
    assert "actions/download-artifact" in workflow
    assert re.search(r"pypa/gh-action-pypi-publish@[0-9a-f]{40} # release/v1", workflow)
    assert "pypa/gh-action-pypi-publish@release/v1" not in workflow
    assert "PYPI_API_TOKEN" not in workflow


def _job_block(name):
    workflow = Path(".github/workflows/release.yml").read_text()
    after = workflow.split(f"\n  {name}:\n", 1)[1]
    following = re.search(r"^  [a-z][\w-]*:$", after, re.MULTILINE)
    return after[: following.start()] if following else after


def test_mcp_registry_publish_runs_after_pypi_on_v_tags():
    workflow = Path(".github/workflows/release.yml").read_text()
    job = _job_block("mcp-registry-publish")
    top = workflow.split("\njobs:\n", 1)[0]

    assert "needs: pypi-publish" in job
    assert "if: startsWith(github.ref, 'refs/tags/v')" in job
    assert "id-token: write" in job
    for forbidden in ("environment:", "always()", "continue-on-error"):
        assert forbidden not in job
    assert "./mcp-publisher login github-oidc" in job
    assert "./mcp-publisher publish server.json" in job
    assert job.index("login github-oidc") < job.index("publish server.json")
    assert "permissions:\n  contents: read\n" in top
    assert "id-token" not in top
    assert workflow.count("id-token: write") == 2
    assert "secrets." not in workflow
    # No stored credential: nothing runs `gh auth login`, and the only token in
    # this workflow is the read-only GH_TOKEN scoped to the dispatch guard step.
    assert "gh auth login" not in workflow
    assert workflow.count("TOKEN") == 1
    assert "GH_TOKEN: ${{ github.token }}" in workflow


def test_mcp_publisher_download_is_pinned_and_checksum_verified():
    job = _job_block("mcp-registry-publish")

    assert re.search(r"MCP_PUBLISHER_VERSION: v\d+\.\d+\.\d+\n", job)
    assert re.search(
        r"MCP_PUBLISHER_SHA256: [0-9a-f]{64}  # pragma: allowlist secret\n", job
    )
    assert "releases/latest" not in job
    assert "sha256sum --check --strict" in job
    assert job.index("sha256sum --check") < job.index("tar xzf")
    assert "persist-credentials: false" in job
    assert re.search(r"actions/checkout@[0-9a-f]{40} # v", job)


def test_release_build_runs_the_real_clock_freshness_gate_before_building():
    workflow = Path(".github/workflows/release.yml").read_text()
    makefile = Path("Makefile").read_text()
    script = Path("scripts/release_freshness.py").read_text()

    assert workflow.index("make release-freshness") < workflow.index("python -m build")
    assert "release-freshness:\n\tpython3 scripts/release_freshness.py" in makefile
    for example in (
        "approved-smoke",
        "cross-provider-run",
        "frontier-candidates",
        "xai-candidates",
        "flagship-comparison",
        "gpt-6.1-sol-comparison",
        "anthropic-5.5-comparison",
        "anthropic-5.5-checks",
        "glm-5.3-comparison",
        "glm-5.3-openrouter-comparison",
    ):
        assert f'"{example}"' in script
        assert Path(f"examples/{example}.json").is_file()


def test_testpypi_workflow_uses_oidc_and_verifies_the_published_package():
    workflow = Path(".github/workflows/testpypi.yml").read_text()

    assert re.search(r"pypa/gh-action-pypi-publish@[0-9a-f]{40} # release/v1", workflow)

    assert "workflow_dispatch:" in workflow
    assert "environment:" in workflow
    assert "name: testpypi" in workflow
    assert "id-token: write" in workflow
    assert "repository-url: https://test.pypi.org/legacy/" in workflow
    assert "llm-preflight==${VERSION}" in workflow
    assert (
        'llm-preflight --quick "Reply with ok." --models mock:local --no-save'
        in workflow
    )
    assert "TWINE_PASSWORD" not in workflow
    assert "PYPI_API_TOKEN" not in workflow


def test_no_legacy_package_surfaces_remain():
    for path in (
        Path("legacy-pypi-shim"),
        Path("llm_bench"),
        Path(".github/workflows/publish-legacy-shim.yml"),
        Path("docs/migrating-to-llm-preflight.md"),
    ):
        assert not path.exists()


def test_every_workflow_action_is_pinned_to_a_full_commit_sha():
    files = [*sorted(Path(".github/workflows").glob("*.yml")), Path("action.yml")]
    references = [
        (path, match)
        for path in files
        for match in re.findall(
            r"^\s*(?:-\s+)?uses:\s*(\S+)", path.read_text(), re.MULTILINE
        )
    ]

    assert len(references) > len(files)
    for path, reference in references:
        if reference.startswith("./"):
            continue
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", reference), (
            path,
            reference,
        )


def test_native_chinese_smoke_has_three_direct_routes_and_bounded_reasoning(
    snapshot_review_day,
):
    from llm_preflight.client import create_client
    from llm_preflight.plan import check_budget
    from llm_preflight.pricing import estimate_sample_cost, resolve_pricing

    config = load_config(Path("examples/native-chinese-smoke.json"))
    assert [(m["provider"], m["model"]) for m in config["models"]] == [
        ("zai", "glm-5.3"),
        ("deepseek", "deepseek-flash"),
        ("qwen", "qwen3.8-max"),
    ]
    assert config["max_requests"] == 3
    assert config["repetitions"] == 1 and config["warmups"] == 0
    assert config["request"]["retry"]["max_attempts"] == 1
    assert config["request"]["max_output_tokens"] == 4096
    budget = check_budget(config)
    assert budget["requests"] == budget["possible_requests"] == 3
    assert (
        budget["maximum_estimated_cost_usd"] < config["max_estimated_cost_usd"] == 0.1
    )
    for model in config["models"]:
        client = create_client(model, 10)
        assert "openrouter" not in client.endpoint()
        body = client.body(config["prompt"], config["request"])
        assert body["reasoning_effort"] == "low"
        if model["provider"] == "qwen":
            assert body["max_completion_tokens"] == 4096
            assert "max_tokens" not in body
    qwen = resolve_pricing(config["models"])["models"][2]
    assert qwen["cached_input_cost_per_million"] is None
    assert (
        estimate_sample_cost(
            {"input_tokens": 100, "cached_input_tokens": 50, "output_tokens": 10}, qwen
        )
        is None
    )
    assert estimate_sample_cost(
        {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 10}, qwen
    ) == pytest.approx(0.00026)


def test_platform_classifiers_match_lock_support():
    pyproject = Path("pyproject.toml").read_text()
    assert "Operating System :: OS Independent" not in pyproject
    assert "Operating System :: POSIX :: Linux" in pyproject
    assert "Operating System :: MacOS" in pyproject
    assert "Linux and macOS" in Path("README.md").read_text()


def test_the_shipped_example_config_plans(monkeypatch, capsys):
    example = Path(__file__).parents[1] / "benchmark.example.json"
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(example), "--dry-run"])

    cli.main()

    assert "Traceback" not in capsys.readouterr().err
