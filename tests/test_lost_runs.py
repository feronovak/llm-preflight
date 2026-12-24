"""Configs the dry run accepted that then lost, mis-priced or mis-judged a run."""

import json
import shlex
import sys

import pytest

from llm_preflight import cli, mcp
from llm_preflight.runner import load_config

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
        {"name": 2026},
        {"name": ["a"]},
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
        "number-name",
        "list-name",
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


@pytest.mark.parametrize("mode", ["--smoke", "--migration-check"])
def test_run_with_a_number_name_is_saved_in_a_named_mode(
    tmp_path, monkeypatch, capsys, mode
):
    config = _config(tmp_path, name=2026)
    results = tmp_path / "results"

    code, _, err = _cli(monkeypatch, capsys, config, mode, "--output-dir", results)

    assert code in (1, 3), err
    assert len(list(results.glob("*-2026-*.summary.md"))) == 1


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

    command = cli._change_plan_commands(config, tmp_path / "benchmark.json")[-1]
    args = shlex.split(command.removeprefix(cli._display_command()))
    code, out, err = _cli(monkeypatch, capsys, *args)

    assert code == 0, err
    assert json.loads(out)["tests"] == ["one", "two"]


@pytest.mark.parametrize(
    "settings",
    [{"prompt": None}, {"prompt": "Hi.", "environments": {"ci": {"prompt": None}}}],
    ids=["config", "environment"],
)
@pytest.mark.parametrize("mode", [["--dry-run"], ["--no-save"]], ids=["plan", "run"])
def test_null_prompt_counts_as_not_set(tmp_path, monkeypatch, capsys, settings, mode):
    config = _config(
        tmp_path, **settings, prompts=[{"name": "one", "prompt": "Reply ok."}]
    )
    environment = ["--env", "ci"] if "environments" in settings else []

    code, _, err = _cli(monkeypatch, capsys, config, *environment, *mode)

    assert code == 2, err
    assert SELECT_PROMPT in err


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

    command = cli._change_plan_commands(config, tmp_path / "benchmark.json")[-1]
    args = shlex.split(command.removeprefix(cli._display_command()))
    code, _, err = _cli(monkeypatch, capsys, *args)

    assert code == 0, err


def test_canary_does_not_approve_prompts_without_a_selection(
    tmp_path, monkeypatch, capsys
):
    config = _config(
        tmp_path, prompt=..., prompts=[{"name": "one", "prompt": "Reply ok."}]
    )
    approval = tmp_path / "approval.json"

    code, _, err = _cli(
        monkeypatch,
        capsys,
        *("canary", "approve", config, "--approval", approval),
        *("--period-ceiling-usd", "1", "--period-max-requests", "10"),
        *("--note", "reviewed", "--expires-at", "2099-01-01T00:00:00+00:00"),
    )

    assert code == 2
    assert SELECT_PROMPT in err
    assert not approval.exists()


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
