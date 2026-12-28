"""Configs the dry run accepted that then lost, mis-priced or mis-judged a run."""

import json
import shlex
import sys

import pytest

from llm_preflight import cli, mcp
from llm_preflight import compare as comparison
from llm_preflight import decision as decisions
from llm_preflight import plan as planning
from llm_preflight.commands import common
from llm_preflight.commands import run as run_command
from llm_preflight.config import load_config

MOCK = {"provider": "mock", "model": "local", "response": "ok"}
SELECT_PROMPT = "select a custom prompt"


def _config(directory, **settings):
    """A mock config; a setting given as `...` is left out."""
    path = directory / "benchmark.json"
    config = {"prompt": "Reply ok.", "models": [MOCK], "warmups": 0, **settings}
    path.write_text(json.dumps({k: v for k, v in config.items() if v is not ...}))
    return path


def _cli(monkeypatch, capsys, *args):
    """Exit code, stdout and stderr of one CLI invocation."""
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *map(str, args)])
    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _mcp(workspace, tool, **arguments):
    return mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": tool,
                "arguments": arguments,
                "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"},
            },
        },
        workspace,
    )


@pytest.mark.parametrize(
    "settings",
    [
        {"validation": None},
        {"name": None},
        {"name": "n" * 300},
        {
            "prompt": ...,
            "prompts": [{"name": "one", "prompt": "Reply ok.", "validation": None}],
            "profiles": "one",
        },
        {"environments": {"ci": {"validation": None, "name": None}}},
    ],
    ids=[
        "validation",
        "null-name",
        "long-name",
        "prompt-validation",
        "environment",
    ],
)
def test_finished_run_is_saved(tmp_path, monkeypatch, capsys, settings):
    config = _config(tmp_path, **settings)
    environment = ["--env", "ci"] if "environments" in settings else []
    results = tmp_path / "results"

    code, _, err = _cli(
        monkeypatch, capsys, config, *environment, "--output-dir", results
    )

    assert code == 3, err  # a mock-only run is inconclusive
    assert len(list(results.glob("*.summary.md"))) == 1


def test_prompts_without_a_selection_are_not_priced(tmp_path, monkeypatch, capsys):
    config = _config(
        tmp_path, prompt=..., prompts=[{"name": "long", "prompt": "word " * 10000}]
    )

    code, _, err = _cli(monkeypatch, capsys, config, "--dry-run")
    selected, out, _ = _cli(
        monkeypatch, capsys, config, "--dry-run", "--prompt", "long", "--json"
    )

    assert code == 2
    assert SELECT_PROMPT in err
    assert selected == 0
    assert json.loads(out)["requests"] == 5


def test_change_plan_recommends_a_dry_run_that_runs(tmp_path, monkeypatch, capsys):
    prompts = [{"name": name, "prompt": "Reply ok."} for name in ("one", "two")]
    config = load_config(_config(tmp_path, prompt=..., prompts=prompts))

    command = run_command._change_plan_commands(config, tmp_path / "benchmark.json")[-1]
    args = shlex.split(command.removeprefix(common.display_command()))
    code, out, err = _cli(monkeypatch, capsys, *args)

    assert code == 0, err
    assert json.loads(out)["tests"] == ["one", "two"]


@pytest.mark.parametrize(
    "settings",
    [{"prompt": None}, {"prompt": "Hi.", "environments": {"ci": {"prompt": None}}}],
    ids=["config", "environment"],
)
@pytest.mark.parametrize("mode", [["--dry-run"], ["--no-save"]], ids=["plan", "run"])
@pytest.mark.usefixtures("own_results")
def test_null_prompt_counts_as_not_set(tmp_path, monkeypatch, capsys, settings, mode):
    config = _config(
        tmp_path, **settings, prompts=[{"name": "one", "prompt": "Reply ok."}]
    )
    environment = ["--env", "ci"] if "environments" in settings else []

    code, _, err = _cli(monkeypatch, capsys, config, *environment, *mode)

    assert code == 2, err
    assert SELECT_PROMPT in err


@pytest.mark.usefixtures("own_results")
def test_null_prompt_alone_is_refused_before_any_request(tmp_path, monkeypatch, capsys):
    config = _config(tmp_path, prompt=None)

    code, _, err = _cli(monkeypatch, capsys, config, "--no-save")

    assert code == 2, err
    assert "'prompt' must be a string, got null" in err


def test_null_prompt_does_not_stop_a_built_in_test(tmp_path, monkeypatch, capsys):
    config = _config(tmp_path, prompt=None)
    results = tmp_path / "results"

    code, _, err = _cli(
        monkeypatch,
        capsys,
        *(config, "--tests", "quick-migration-check", "--output-dir", results),
    )

    assert code == 1, err  # the mock reply fails the built-in test
    assert len(list(results.glob("*.summary.md"))) == 1


@pytest.mark.parametrize("prompt", [["a"], {"a": 1}], ids=["list", "object"])
@pytest.mark.parametrize("mode", [["--dry-run"], ["--no-save"]], ids=["plan", "run"])
def test_prompt_that_is_not_text_is_refused(
    tmp_path, monkeypatch, capsys, prompt, mode
):
    config = _config(tmp_path, prompt=prompt)

    code, _, err = _cli(monkeypatch, capsys, config, *mode)

    assert code == 2, err
    assert "'prompt' must be a string" in err


@pytest.mark.parametrize(
    "names", [["a,b"], ["a,b", "c"], ["a,b", "c,d"]], ids=["one", "mixed", "all"]
)
def test_change_plan_handles_a_comma_in_a_prompt_name(
    tmp_path, monkeypatch, capsys, names
):
    prompts = [{"name": name, "prompt": "Reply ok."} for name in names]
    config = load_config(_config(tmp_path, prompt=..., prompts=prompts))

    command = run_command._change_plan_commands(config, tmp_path / "benchmark.json")[-1]
    args = shlex.split(command.removeprefix(common.display_command()))
    code, _, err = _cli(monkeypatch, capsys, *args)

    assert code == 0, err


# The `contract_sha256` that `main` at 31f3036 gave these configs, which ran
# there. A changed value would invalidate records and baselines.
ONE = {"name": "one", "prompt": "Reply ok."}
CONTRACT_WITH_VALIDATION = "ec28a3034bb325884b5d3519a570dbb56159e40539d48ff9e6e85d30f6a3ac10"  # pragma: allowlist secret


@pytest.mark.parametrize(
    ("settings", "flags", "contract"),
    [
        (
            {"validation": None, "prompts": [ONE], "profiles": "one"},
            [],
            CONTRACT_WITH_VALIDATION,
        ),
        (
            {"prompts": [{**ONE, "validation": None}]},
            [],
            "c2ed6ac1ca81944ff7c7e7170b7f648258d05ee63ff06a6b008ecc3fd34a4f08",  # pragma: allowlist secret
        ),
        (
            {
                "prompts": [ONE],
                "profiles": "one",
                "environments": {"ci": {"validation": None}},
            },
            ["--env", "ci"],
            CONTRACT_WITH_VALIDATION,
        ),
        (
            {"prompt": None, "prompts": [ONE]},
            ["--prompt", "one"],
            "7c77c9f2312155404c8b217ffe37d8292a107e9bf0c97d6a330c455901fcd36e",  # pragma: allowlist secret
        ),
    ],
    ids=["validation", "prompt-validation", "environment", "prompt"],
)
@pytest.mark.usefixtures("own_results")
def test_config_that_ran_before_keeps_its_contract_hash(
    tmp_path, monkeypatch, capsys, settings, flags, contract
):
    config = _config(tmp_path, **settings)

    code, out, err = _cli(monkeypatch, capsys, config, *flags, "--json", "--no-save")

    assert code == 3, err
    assert json.loads(out)["provenance"]["contract_sha256"] == contract


@pytest.mark.parametrize(
    ("name", "shown"),
    [(None, "local")],
    ids=["null"],
)
def test_finished_run_is_saved_with_any_model_name(
    tmp_path, monkeypatch, capsys, name, shown
):
    config = _config(tmp_path, models=[{**MOCK, "name": name}])
    results = tmp_path / "results"

    code, _, err = _cli(monkeypatch, capsys, config, "--output-dir", results)

    assert code == 3, err
    assert len(list(results.glob("*.summary.md"))) == 1
    saved = next(results.glob("*.json"))
    assert json.loads(saved.read_text())["models"][0]["name"] == shown


def test_model_with_a_number_name_is_matched_to_its_config_entry():
    entries = [{**MOCK, "name": 5, "response": "a"}, {**MOCK, "name": 6}]
    result_model = {"provider": "mock", "model": "local", "name": "5"}

    match = comparison.matching_source_model(result_model, {"models": entries})

    assert match == entries[0]


def test_refusal_says_how_to_select_a_prompt(tmp_path):
    _config(tmp_path, prompt=..., prompts=[ONE])

    response = json.dumps(_mcp(tmp_path, "dry_run_plan", config="benchmark.json"))

    for way in ("--prompt", "--tests", "'profiles'"):
        assert way in response


@pytest.mark.parametrize("flags", [[], ["--json"]], ids=["text", "json"])
def test_plan_names_a_null_name_as_the_result_does(
    tmp_path, monkeypatch, capsys, flags
):
    config = _config(tmp_path, name=None)

    code, out, err = _cli(monkeypatch, capsys, config, "--dry-run", *flags)

    assert code == 0, err
    name = json.loads(out)["benchmark"] if flags else out
    assert "llm-benchmark" in name


def test_approval_receipt_for_a_null_name_still_verifies(tmp_path, monkeypatch, capsys):
    config = _config(tmp_path, name=None)
    receipt = tmp_path / "receipt.json"
    record = ["--approval-receipt", receipt, "--approval-note", "reviewed"]
    record += ["--approval-expires-at", "2099-01-01T00:00:00+00:00"]
    _cli(monkeypatch, capsys, config, "--dry-run", *record)

    plan = planning.dry_run_plan(load_config(config))

    assert plan["benchmark"] is None  # the hashed plan is as before
    code, _, err = _cli(
        monkeypatch,
        capsys,
        *(config, "--dry-run", "--verify-approval-receipt", receipt),
    )
    assert code == 0, err


def test_mcp_does_not_price_prompts_without_a_selection(tmp_path):
    _config(tmp_path, prompt=..., prompts=[{"name": "one", "prompt": "Reply ok."}])

    response = _mcp(tmp_path, "dry_run_plan", config="benchmark.json")

    assert response["result"]["isError"] is True
    assert SELECT_PROMPT in json.dumps(response)


def _quick(config, *extra):
    models = "mock:a,mock:b,mock:c"
    return [config, "--quick", "Reply ok.", "--models", models, "--dry-run", *extra]


@pytest.mark.parametrize(
    ("settings", "extra"),
    [
        ({"max_requests": 1}, []),
        ({"environments": {"ci": {"max_requests": 1}}}, ["--env", "ci"]),
    ],
    ids=["config", "environment"],
)
def test_quick_applies_the_limits_of_a_given_config(
    tmp_path, monkeypatch, capsys, settings, extra
):
    config = _config(tmp_path, **settings)

    code, out, err = _cli(monkeypatch, capsys, *_quick(config, *extra))

    assert code == 2
    assert "exceed max_requests 1" in out + err


def test_quick_takes_only_the_limits_from_a_config(tmp_path, monkeypatch, capsys):
    config = _config(
        tmp_path,
        max_requests=10,
        repetitions=50,
        environments={"ci": {"models": [MOCK], "repetitions": 7}},
    )

    code, out, err = _cli(monkeypatch, capsys, *_quick(config, "--env", "ci", "--json"))

    assert code == 0, err
    assert json.loads(out)["requests"] == 3


@pytest.mark.parametrize(
    ("setting", "refusal"),
    [
        ({"max_estimated_cost_usd": 1}, "cannot enforce max_estimated_cost_usd"),
        ({"require_current_pricing": True}, planning.COVERAGE_REFUSAL),
    ],
    ids=["cost-cap", "current-pricing"],
)
def test_quick_applies_the_price_limits_of_a_given_config(
    tmp_path, monkeypatch, capsys, setting, refusal
):
    config = _config(tmp_path, **setting)
    quick = ("--quick", "Reply ok.", "--models", "openai:unpriced-model")

    code, out, err = _cli(
        monkeypatch, capsys, config, *quick, "--dry-run", "--no-env-file"
    )

    assert code == 2
    assert refusal in out + err


def _partly_valid_profile_run(tmp_path, monkeypatch, capsys, *args):
    """A profiled run whose reply passes two of the three cases."""
    model = {"provider": "mock", "model": "partly", "response": "Paris email"}
    config = _config(tmp_path, models=[model])
    run = (config, "--tests", "quick-migration-check", "--no-save")
    return _cli(monkeypatch, capsys, *run, *args)


@pytest.mark.usefixtures("own_results")
def test_partly_valid_profile_fails_the_decision(tmp_path, monkeypatch, capsys):
    code, out, err = _partly_valid_profile_run(
        tmp_path, monkeypatch, capsys, "--ci", "--json"
    )

    result = json.loads(out)
    assert 0.5 < result["models"][0]["profiles"][0]["summary"]["valid_output_rate"] < 1
    assert result["decision"]["reason_code"] == "contract_failure"
    assert code == 1, err


@pytest.mark.usefixtures("own_results")
def test_partly_valid_profile_is_reported_as_failed(tmp_path, monkeypatch, capsys):
    _, out, err = _partly_valid_profile_run(tmp_path, monkeypatch, capsys)

    rows = [line.split() for line in out.splitlines() if "partly" in line]
    assert any("FAIL" in row for row in rows), out + err
    assert not any("PASS" in row for row in rows), out


def test_profile_with_no_requests_is_a_failed_model():
    model = {"profiles": [{"summary": {"requests": 0, "failed": 0}}]}

    assert decisions.model_failed(model)


@pytest.mark.parametrize("stop_on", ["any_fail", "test_fail", 1])
def test_misspelt_stop_on_is_refused(tmp_path, monkeypatch, capsys, stop_on):
    config = _config(tmp_path, stop_on=stop_on)

    code, _, err = _cli(monkeypatch, capsys, config, "--dry-run")

    assert code == 2
    assert "'stop_on' must be" in err


@pytest.mark.parametrize("stop_on", [None, "none", "api-error", "any-fail"])
def test_known_stop_on_is_accepted(tmp_path, monkeypatch, capsys, stop_on):
    config = _config(tmp_path, stop_on=stop_on)

    code, _, err = _cli(monkeypatch, capsys, config, "--dry-run")

    assert code == 0, err


@pytest.fixture
def added_failing_model(tmp_path, monkeypatch, capsys):
    """A passing baseline and a result that adds a model which fails."""
    added = {"provider": "mock", "model": "new", "response": "no"}
    paths = []
    for label, models in (("baseline", [MOCK]), ("current", [MOCK, added])):
        directory = tmp_path / label
        directory.mkdir()
        config = _config(directory, validation={"exact": "ok"}, models=models)
        _cli(monkeypatch, capsys, config, "--output-dir", directory)
        paths.append(next(p for p in directory.glob("*.json") if p != config))
    return paths


def test_diff_ci_fails_when_the_current_result_failed(
    added_failing_model, monkeypatch, capsys
):
    code, out, _ = _cli(
        monkeypatch, capsys, "--diff", *added_failing_model, "--ci", "--json"
    )

    report = json.loads(out)
    assert code == 1
    assert report["ok"] is False
    assert "current result's own decision is fail" in " ".join(report["warnings"])


def test_mcp_diff_is_not_ok_when_the_current_result_failed(
    added_failing_model, tmp_path
):
    baseline, current = (str(p.relative_to(tmp_path)) for p in added_failing_model)

    response = _mcp(tmp_path, "diff_baseline", baseline=baseline, current=current)

    assert response["result"]["structuredContent"]["ok"] is False


def _saved_result(directory, name="result.json", summary=None, **top):
    """A one-model result; `decision` and other top-level keys are as given."""
    summary = {"success_rate": 1.0, "valid_output_rate": 1.0, **(summary or {})}
    path = directory / name
    path.write_text(json.dumps({"models": [{"name": "m", "summary": summary}], **top}))
    return path


_INCONCLUSIVE = {"state": "inconclusive"}
_UNPROVEN = "the current result's own decision is inconclusive"


@pytest.mark.parametrize("flags", [(), ("--json",)], ids=["text", "json"])
def test_diff_ci_exits_3_when_the_current_result_is_inconclusive(
    tmp_path, monkeypatch, capsys, flags
):
    baseline = _saved_result(tmp_path, "baseline.json")
    current = _saved_result(tmp_path, "current.json", decision=_INCONCLUSIVE)
    arguments = ("--diff", baseline, current, *flags)

    code, out, _ = _cli(monkeypatch, capsys, *arguments, "--ci")

    assert code == 3
    assert _UNPROVEN in out
    assert _cli(monkeypatch, capsys, *arguments)[0] == 0


@pytest.mark.parametrize(
    "top",
    [
        {"summary": {"success_rate": 0.0}, "decision": _INCONCLUSIVE},
        {"cancelled": True, "decision": _INCONCLUSIVE},
    ],
    ids=["regressed", "cancelled"],
)
def test_diff_ci_exits_1_when_an_inconclusive_result_also_regressed(
    tmp_path, monkeypatch, capsys, top
):
    baseline = _saved_result(tmp_path, "baseline.json")
    current = _saved_result(tmp_path, "current.json", **top)

    assert _cli(monkeypatch, capsys, "--diff", baseline, current, "--ci")[0] == 1


@pytest.mark.parametrize(
    "decision",
    ["pass", None, {}, {"state": "maybe"}, {"state": ["pass"]}],
    ids=["string", "null", "empty", "unknown-state", "list-state"],
)
def test_compare_results_treats_an_unreadable_decision_as_inconclusive(
    tmp_path, monkeypatch, capsys, decision
):
    baseline = _saved_result(tmp_path, "baseline.json")
    current = _saved_result(tmp_path, "current.json", decision=decision)

    code, out, _ = _cli(
        monkeypatch, capsys, "--diff", baseline, current, "--ci", "--json"
    )

    report = json.loads(out)
    assert code == 3
    assert report["ok"] is False
    assert _UNPROVEN in report["warnings"]


def test_mcp_diff_is_not_ok_when_the_current_result_is_inconclusive(tmp_path):
    _saved_result(tmp_path, "baseline.json")
    _saved_result(tmp_path, "current.json", decision=_INCONCLUSIVE)

    response = _mcp(
        tmp_path, "diff_baseline", baseline="baseline.json", current="current.json"
    )

    report = response["result"]["structuredContent"]
    assert report["ok"] is False
    assert _UNPROVEN in report["warnings"]


@pytest.mark.parametrize("bad", ["baseline", "current"])
def test_diff_ci_exits_2_on_a_nan_rate(tmp_path, monkeypatch, capsys, bad):
    paths = [
        _saved_result(
            tmp_path,
            f"{side}.json",
            summary={"success_rate": float("nan")} if side == bad else None,
        )
        for side in ("baseline", "current")
    ]

    code, _, err = _cli(monkeypatch, capsys, "--diff", *paths, "--ci")
    response = _mcp(
        tmp_path, "diff_baseline", baseline="baseline.json", current="current.json"
    )

    assert code == 2
    assert "not a finite number" in err
    assert response["result"]["isError"] is True


@pytest.mark.usefixtures("own_results")
def test_baseline_ci_keeps_exit_3_for_an_inconclusive_run(
    tmp_path, monkeypatch, capsys
):
    config = _config(tmp_path, validation={"exact": "ok"})
    _cli(monkeypatch, capsys, config, "--output-dir", tmp_path / "out")
    baseline = next((tmp_path / "out").glob("*.json"))
    run = (config, "--baseline", baseline, "--ci", "--no-save")

    code, out, _ = _cli(monkeypatch, capsys, *run)
    json_code, json_out, _ = _cli(monkeypatch, capsys, *run, "--json")

    assert code == json_code == 3
    assert "Decision: inconclusive (exit 3)" in out
    assert json.loads(json_out)["baseline_diff"]["ok"] is False


@pytest.mark.usefixtures("own_results")
def test_baseline_with_a_nan_rate_exits_2_before_any_request(
    tmp_path, monkeypatch, capsys
):
    calls = []
    monkeypatch.setattr(
        "llm_preflight.runner.run_benchmark", lambda *a, **k: calls.append(1)
    )
    baseline = _saved_result(
        tmp_path, "baseline.json", summary={"success_rate": float("nan")}
    )

    code, _, err = _cli(
        monkeypatch, capsys, _config(tmp_path), "--baseline", baseline, "--ci"
    )

    assert code == 2
    assert "not a finite number" in err
    assert calls == []
