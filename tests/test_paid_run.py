"""A paid run that is stopped or cannot be saved keeps its finished results."""

from __future__ import annotations

import ast
import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from llm_preflight import cli, client, compare, decision, mcp, reporting, runner
from llm_preflight.client import MockClient

ROOT = Path(__file__).resolve().parent.parent
MODEL = {"provider": "mock", "model": "m", "base_url": "https://mock.invalid"}


def _config(**settings):
    base = {"prompt": "hi", "models": [MODEL], "repetitions": 6, "warmups": 0}
    return {**base, **settings}


def _stop_after(monkeypatch, count, signum=signal.SIGINT, adapter=MockClient):
    """Send `signum` to this process during the `count`th attempt.

    That attempt and every later one are answered only once the stop is set.
    """
    sent = []
    reply = MockClient.run
    lock = threading.Lock()

    def run(self, prompt, options):
        with lock:
            sent.append(1)
            number = len(sent)
        if number == count:
            os.kill(os.getpid(), signum)
        if number >= count:
            assert self.stop.wait(5)
        return reply(self, prompt, options)

    monkeypatch.setattr(adapter, "run", run)
    return sent


def _stopped(config, output_dir, **kwargs):
    with pytest.raises(runner.RunStopped) as stopped:
        runner.paid_run(config, output_dir, **kwargs)
    return stopped.value


def test_stopped_run_with_every_finished_cost_known_is_only_partial(
    monkeypatch, tmp_path
):
    _stop_after(monkeypatch, 2)
    price = {"input_cost_per_million": 1, "output_cost_per_million": 1}

    result = _stopped(_config(models=[{**MODEL, **price}]), tmp_path).result

    coverage = result["cost_coverage"]
    assert coverage["known_requests"] == result["cancelled"]["finished"] > 0
    assert coverage["missing_usage_requests"] == 0
    assert coverage["missing_price_requests"] == 0
    assert result["priced_cost_usd"] > 0
    assert result["cost_confidence"] == "partial"
    assert result["total_estimated_cost_usd"] is None


@pytest.mark.parametrize("state", ["queued", "running"])
def test_no_attempt_after_stop(monkeypatch, tmp_path, state):
    sent = _stop_after(monkeypatch, 2)
    config = _config(concurrency=1 if state == "queued" else 3, warmups=0)

    stopped = _stopped(config, tmp_path)

    in_flight = 1 if state == "queued" else 3
    assert len(sent) <= 1 + in_flight
    cancelled = stopped.result["cancelled"]
    assert cancelled == {
        "signal": "SIGINT",
        "planned": 6,
        "finished": len(sent),
        "unanswered": 0,
    }
    assert json.loads(stopped.path.read_text())["cancelled"] == cancelled
    assert not list(tmp_path.glob("*.partial.jsonl"))


def test_no_attempt_after_stop_in_a_retry_wait(monkeypatch, tmp_path):
    attempts = []

    def fail(self, prompt, options, api_key):
        attempts.append(1)
        threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM)).start()
        raise TimeoutError("timed out")

    monkeypatch.setattr(MockClient, "run", client.ProviderClient.run)
    monkeypatch.setattr(MockClient, "_send", fail)
    config = _config(
        repetitions=1,
        request={"retry": {"max_attempts": 3, "backoff_seconds": 30}},
    )
    started = time.monotonic()

    stopped = _stopped(config, tmp_path)

    assert time.monotonic() - started < 10
    assert len(attempts) == 1
    assert stopped.signum == signal.SIGTERM
    sample = stopped.result["models"][0]["samples"][0]
    assert sample["attempts"] == 1 and sample["retry_reasons"] == []


def test_a_stop_before_the_next_model_sends_it_nothing(monkeypatch, tmp_path):
    sent = _stop_after(monkeypatch, 1)
    config = _config(models=[MODEL, {**MODEL, "model": "second"}], repetitions=1)

    stopped = _stopped(config, tmp_path)

    assert len(sent) == 1
    assert [model["model"] for model in stopped.result["models"]] == ["m"]
    assert stopped.result["cancelled"]["planned"] == 2


def test_stopped_profile_run_saves_its_report(monkeypatch, tmp_path):
    sent = _stop_after(monkeypatch, 1)
    profiles = ["quick-migration-check", "concurrency-health-check"]
    config = {"models": [MODEL], "profiles": profiles, "warmups": 1}

    stopped = _stopped(config, tmp_path)

    assert len(sent) == 1
    report = stopped.path.with_suffix(".md").read_text()
    assert "The run was stopped: 1 of " in report
    # Tests that were never sent are not failures.
    assert "| m | STOPPED | - |" in report


def test_stopped_run_does_not_hang_on_an_open_request(monkeypatch, tmp_path):
    release = threading.Event()
    reply = MockClient.run

    def hang(self, prompt, options):
        os.kill(os.getpid(), signal.SIGINT)
        release.wait(30)
        return reply(self, prompt, options)

    monkeypatch.setattr(MockClient, "run", hang)
    monkeypatch.setattr(runner, "STOP_GRACE_SECONDS", 0.3)
    started = time.monotonic()
    try:
        stopped = _stopped(_config(warmups=1), tmp_path)
    finally:
        release.set()

    assert time.monotonic() - started < 10
    assert stopped.result["cancelled"]["unanswered"] == 1
    assert stopped.result["cancelled"]["finished"] == 0


def _child(tmp_path, body):
    """Start a run whose third request hangs, in a process of its own."""
    script = tmp_path / "child.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import pathlib, sys, time
            from llm_preflight import runner
            from llm_preflight.client import MockClient

            sent = []
            reply = MockClient.run

            def run(self, prompt, options):
                sent.append(1)
                if len(sent) == 3:
                    pathlib.Path({str(tmp_path / "hung")!r}).touch()
                    time.sleep(60)
                return reply(self, prompt, options)

            MockClient.run = run
            {body}
            runner.paid_run(
                {_config(warmups=1, concurrency=1)!r},
                pathlib.Path({str(tmp_path / "results")!r}),
            )
            """
        )
    )
    process = subprocess.Popen(
        [sys.executable, str(script)],
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + 20
    while not (tmp_path / "hung").exists():
        assert process.poll() is None and time.monotonic() < deadline
        time.sleep(0.02)
    return process


def _partial_lines(output_dir):
    (partial,) = output_dir.glob("*.partial.jsonl")
    assert stat.S_IMODE(partial.stat().st_mode) == 0o600
    return partial, [json.loads(line) for line in partial.read_text().splitlines()]


def _wait_for_partial_lines(output_dir, count):
    """The third request can start before the second reply is written."""
    deadline = time.monotonic() + 20
    while (
        sum(p.read_bytes().count(b"\n") for p in output_dir.glob("*.partial.jsonl"))
        < count
    ):
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_killed_run_leaves_finished_samples(tmp_path):
    process = _child(tmp_path, "")
    _wait_for_partial_lines(tmp_path / "results", 2)
    process.kill()
    process.communicate(timeout=20)

    partial, lines = _partial_lines(tmp_path / "results")

    assert [line["phase"] for line in lines] == ["warmup", "measured"]
    assert all(line["model"] == "m" and line["sample"]["ok"] for line in lines)
    assert not list((tmp_path / "results").glob("*.json"))
    with pytest.raises(ValueError, match="not"):
        compare.load_saved_result(partial, "--baseline")


def test_second_interrupt_exits_at_once(tmp_path):
    process = _child(tmp_path, "runner.STOP_GRACE_SECONDS = 60")
    _wait_for_partial_lines(tmp_path / "results", 2)
    process.send_signal(signal.SIGINT)
    assert process.stderr.readline().startswith(b"Stopping")
    started = time.monotonic()
    process.send_signal(signal.SIGINT)
    process.communicate(timeout=20)

    assert time.monotonic() - started < 10
    assert process.returncode == 130
    assert len(_partial_lines(tmp_path / "results")[1]) == 2


@pytest.mark.parametrize(
    ("save_responses", "kept"), [(False, False), (True, True), ("failures", False)]
)
def test_partial_file_is_redacted(monkeypatch, tmp_path, save_responses, kept):
    secret = "sk-proj-" + "a1B2c3D4" * 4  # pragma: allowlist secret
    seen = []

    def save(result, output_dir):
        seen.append(_partial_lines(output_dir)[0].read_text())
        return output_dir / "result.json"

    monkeypatch.setattr(runner, "save_result", save)
    model = {**MODEL, "response": f"reply {secret}"}
    config = _config(
        models=[model], repetitions=1, warmups=1, save_responses=save_responses
    )

    runner.paid_run(config, tmp_path)

    assert secret not in seen[0]
    assert seen[0].count('"response"') == (2 if kept else 0)


def test_cancelled_result_is_never_pass(monkeypatch, tmp_path):
    # Every planned request answered: only the stop keeps this from a pass.
    _stop_after(monkeypatch, 1)
    stopped = _stopped(_config(repetitions=1), tmp_path)
    result = json.loads(stopped.path.read_text())

    assert result["decision"]["state"] == "inconclusive"
    assert result["decision"]["reason_code"] == "run_cancelled"
    assert decision.build_decision(result)["reason_code"] == "run_cancelled"
    assert result["cost_confidence"] != "complete"
    assert result["total_estimated_cost_usd"] is None
    assert compare.compare_results(result, result)["ok"] is False
    assert "**Decision:** inconclusive" in reporting.render_job_summary(result)
    for text in (reporting.console_report(result), reporting.report(result)):
        assert "inconclusive" in text
        assert "STOPPED" in text
        assert "PASS" not in text
        assert "Recommended: **" not in text


# A live route with a price, answered in-process: unlike a mock run, it can pass.
PRICED = {
    "provider": "openai_compatible",
    "model": "m",
    "base_url": "https://example.com/v1",
    "input_cost_per_million": 1,
    "output_cost_per_million": 1,
    "pricing_metadata": {
        "source": "test",
        "as_of": datetime.now(timezone.utc).date().isoformat(),
    },
}


def _cli(monkeypatch, *argv):
    """Run the command line and return its exit code."""
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    try:
        cli.main()
    except SystemExit as ended:
        return ended.code
    return 0


@pytest.mark.parametrize("stopped", [False, True], ids=["finished", "stopped"])
def test_cancelled_result_is_never_pass_downstream(monkeypatch, tmp_path, stopped):
    # Every request is answered either way, so only the stop can refuse the result.
    adapter = client.OpenAICompatibleClient
    if stopped:
        _stop_after(monkeypatch, 1, adapter=adapter)
    else:
        monkeypatch.setattr(adapter, "run", MockClient.run)
    # The gate only accepts a record made by a CI run of its repository.
    for name, value in (
        ("REPOSITORY", "acme/app"),
        ("WORKFLOW", "preflight"),
        ("RUN_ID", "1"),
        ("RUN_ATTEMPT", "1"),
        ("SHA", "a" * 40),
        ("SERVER_URL", "https://github.com"),
    ):
        monkeypatch.setenv(f"GITHUB_{name}", value)
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(_config(models=[PRICED], repetitions=1)))
    assert _cli(monkeypatch, str(path)) == (130 if stopped else 0)
    (saved,) = (tmp_path / "results").glob("*.json")
    record = tmp_path / "records" / "run.preflight.json"

    assert _cli(monkeypatch, "attest", str(saved), "--output", str(record)) == 0
    predicate = json.loads(record.read_text())["predicate"]
    assert (predicate["result"] == "PASSED") is not stopped
    gate = _cli(monkeypatch, "gate", str(path), "--records", str(record.parent))
    assert (gate == 0) is not stopped


@pytest.mark.parametrize("save", [True, False])
def test_stopped_command_says_where_the_result_is(monkeypatch, tmp_path, capsys, save):
    _stop_after(monkeypatch, 1, signal.SIGTERM)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "benchmark.json").write_text(json.dumps(_config()))
    argv = ["llm-preflight", "benchmark.json", *([] if save else ["--no-save"])]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as ended:
        cli.main()

    assert ended.value.code == 143
    out, err = capsys.readouterr()
    assert "stopped (SIGTERM): 1 of 6 requests finished" in err
    if save:
        assert "Saved the partial result to results" in err
        assert out == ""
    else:
        assert json.loads(out)["cancelled"]["finished"] == 1
        assert not (tmp_path / "results").exists()


def test_failed_save_prints_result(monkeypatch, tmp_path, capsys):
    def refuse(result, output_dir):
        raise OSError("disk full")

    monkeypatch.setattr(runner, "save_result", refuse)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "benchmark.json").write_text(json.dumps(_config()))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "benchmark.json"])

    with pytest.raises(SystemExit) as ended:
        cli.main()

    assert ended.value.code == 2
    out, err = capsys.readouterr()
    assert len(json.loads(out)["models"][0]["samples"]) == 6
    assert "disk full" in err and ".partial.jsonl" in err
    assert len(_partial_lines(tmp_path / "results")[1]) == 6


def test_full_disk_prints_the_result(tmp_path):
    """The partial write and the save both fail, as on a full disk."""
    resource = pytest.importorskip("resource")
    (tmp_path / "benchmark.json").write_text(json.dumps(_config()))

    def limit_file_size():
        resource.setrlimit(resource.RLIMIT_FSIZE, (1000, 1000))

    done = subprocess.run(
        [sys.executable, "-m", "llm_preflight", "benchmark.json"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"},
        preexec_fn=limit_file_size,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.returncode == 2
    assert len(json.loads(done.stdout)["models"][0]["samples"]) == 6
    assert "could not save the result" in done.stderr
    # The partial file stopped early, so it is not offered as a copy.
    assert "stopped writing" in done.stderr
    assert "are kept in" not in done.stderr
    left = [path.name for path in (tmp_path / "results").iterdir()]
    assert not [name for name in left if name.endswith((".json", ".md"))]


def test_no_save_writes_nothing(tmp_path):
    result, path = runner.paid_run(_config(), tmp_path / "results", save=False)

    assert path is None and result["decision"]
    assert not (tmp_path / "results").exists()


def test_a_run_that_sends_nothing_leaves_no_partial_file(tmp_path):
    with pytest.raises(ValueError, match="max_requests"):
        runner.paid_run(_config(max_requests=1), tmp_path / "results")
    with pytest.raises(ValueError, match=r"base_url|null|prompt"):
        runner.paid_run(_config(prompt=None), tmp_path / "results")

    assert not list(tmp_path.glob("results/*.jsonl"))


def test_discovery_is_read_once(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    reads = []

    def discover(source, *_):
        reads.append(source)
        return [{**MODEL, "model": f"found-{len(reads)}"}]

    monkeypatch.setattr("llm_preflight.catalog.discover_models", discover)
    config = _config(
        models=[], discovery=[{"provider": "openai", "limit": 1}], max_requests=12
    )

    result, _path = runner.paid_run(config, tmp_path)

    assert len(reads) == 1
    assert [model["model"] for model in result["models"]] == ["found-1"]


@pytest.mark.parametrize("flags", [[], ["--no-save"]], ids=["saved", "no-save"])
def test_surrogate_in_the_prompt_keeps_the_result(monkeypatch, tmp_path, capsys, flags):
    monkeypatch.setattr(client.OpenAICompatibleClient, "run", MockClient.run)
    monkeypatch.chdir(tmp_path)
    config = _config(models=[PRICED], prompt="a\ud800b", repetitions=1)
    (tmp_path / "benchmark.json").write_text(json.dumps(config))

    assert _cli(monkeypatch, "benchmark.json", "--json", *flags) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["prompt_sha256"] == result["provenance"]["prompts"][0]["sha256"]
    assert len(list(tmp_path.glob("results/*.json"))) == (0 if flags else 1)


def test_error_after_the_requests_names_the_partial_file(monkeypatch, tmp_path, capsys):
    def broken(*args):
        raise ValueError("no result")

    monkeypatch.setattr(runner, "_build_result", broken)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "benchmark.json").write_text(json.dumps(_config()))

    assert _cli(monkeypatch, "benchmark.json") == 2

    partial, lines = _partial_lines(tmp_path / "results")
    assert len(lines) == 6
    assert f"kept in results/{partial.name}" in capsys.readouterr().err


def test_stopped_run_attests_unsent_tests_as_warned(monkeypatch, tmp_path):
    _stop_after(monkeypatch, 1)
    monkeypatch.chdir(tmp_path)
    profiles = ["quick-migration-check", "concurrency-health-check"]
    config = _config(profiles=profiles, warmups=1, repetitions=1)
    (tmp_path / "benchmark.json").write_text(json.dumps(config))
    assert _cli(monkeypatch, "benchmark.json") == 130
    (saved,) = (tmp_path / "results").glob("*.json")

    assert _cli(monkeypatch, "attest", str(saved), "--output", "record.json") == 0

    predicate = json.loads((tmp_path / "record.json").read_text())["predicate"]
    assert predicate["failedTests"] == []
    assert sorted(predicate["warnedTests"]) == sorted(
        f"mock:m/{name}" for name in profiles
    )


def test_mcp_run_checks_and_runs_one_discovery(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    reads = []

    def discover(source, *_):
        reads.append(source)
        return [{**PRICED, "model": f"found-{n}"} for n in range(len(reads))]

    monkeypatch.setattr("llm_preflight.catalog.discover_models", discover)
    monkeypatch.setattr(client.OpenAICompatibleClient, "run", MockClient.run)
    config = _config(
        models=[], discovery=[{"provider": "openai", "limit": 1}], max_requests=2
    )
    config["repetitions"] = 1
    (tmp_path / "benchmark.json").write_text(json.dumps(config))

    reply = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "run_preflight",
                "arguments": {"config": "benchmark.json", "confirm_paid_run": True},
            },
        },
        tmp_path,
    )

    assert len(reads) == 1
    models = reply["result"]["structuredContent"]["models"]
    assert [model["model"] for model in models] == ["found-0"]


def test_surrogate_in_the_config_name_keeps_the_result(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "benchmark.json").write_text(json.dumps(_config(name="a\ud800b")))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "benchmark.json"])

    with pytest.raises(SystemExit) as ended:
        cli.main()

    assert ended.value.code == 3  # mock evidence only
    assert "a\\ud800b" in capsys.readouterr().out
    assert len(list((tmp_path / "results").glob("*a*ud800b*.json"))) == 1


def _replayable(tmp_path, monkeypatch, capsys, **limits):
    """A saved result of a run of six requests, and the config that ran it."""
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(_config(**limits)))
    monkeypatch.chdir(tmp_path)
    assert _cli(monkeypatch, str(path)) == 3  # an unpriced model is inconclusive
    (saved,) = (tmp_path / "results").glob("*.json")
    capsys.readouterr()
    return path, saved


@pytest.mark.parametrize(
    ("saved", "current"),
    [
        ({}, {"max_requests": 1}),
        ({"max_requests": 100}, {"max_requests": 1}),
        ({"max_requests": 30}, {"max_requests": 1000}),
        ({}, {"environments": {"tight": {"max_requests": 1}}}),
    ],
    ids=["new-limit", "current", "saved", "environment"],
)
def test_replay_uses_the_stricter_limit(monkeypatch, tmp_path, capsys, saved, current):
    path, result = _replayable(tmp_path, monkeypatch, capsys, **saved)
    path.write_text(json.dumps(_config(**current)))
    data = json.loads(result.read_text())
    flags = []
    if saved.get("max_requests") == 30:
        data["settings"]["repetitions"] = 31  # more than the saved limit allows
    if "environments" in current:
        flags = ["--env", "tight"]
        data["source_config"]["environments"] = {"tight": {"max_requests": 100}}
    result.write_text(json.dumps(data))

    assert _cli(monkeypatch, "--replay", str(result), *flags) == 2

    assert "exceed max_requests" in capsys.readouterr().err
    assert len(list((tmp_path / "results").glob("*.json"))) == 1


@pytest.mark.parametrize(
    ("current", "named"),
    [
        ({"max_requests": None}, "max_requests"),
        ({"environments": {"tight": {"max_requests": None}}}, "max_requests"),
        ({"environments": {"tight": []}}, "environments.tight"),
        ({"environments": {"tight": ["x"]}}, "environments.tight"),
    ],
    ids=["null", "null-in-environment", "empty-list", "list"],
)
def test_replay_uses_the_stricter_limit_or_refuses_it(
    monkeypatch, tmp_path, capsys, current, named
):
    path, result = _replayable(tmp_path, monkeypatch, capsys)
    path.write_text(json.dumps(_config(**{"max_requests": 100, **current})))
    flags = []
    if "environments" in current:
        flags = ["--env", "tight"]
        data = json.loads(result.read_text())
        data["source_config"]["environments"] = {"tight": {}}
        result.write_text(json.dumps(data))

    assert _cli(monkeypatch, "--replay", str(result), *flags) == 2

    assert named in capsys.readouterr().err
    assert len(list((tmp_path / "results").glob("*.json"))) == 1


def test_replay_refuses_a_wrong_current_limit(monkeypatch, tmp_path, capsys):
    path, result = _replayable(tmp_path, monkeypatch, capsys)
    path.write_text(json.dumps(_config(max_requests="many")))

    assert _cli(monkeypatch, "--replay", str(result)) == 2
    assert "max_requests" in capsys.readouterr().err


def test_every_paid_command_uses_one_entry():
    """Only `runner.paid_run` sends and saves; the MCP server has its own tests."""
    direct = {"run_benchmark", "benchmark_run_lock", "save_result", "create_client"}
    sources = [
        *sorted((ROOT / "llm_preflight" / "commands").glob("*.py")),
        ROOT / "llm_preflight" / "migrate.py",
        ROOT / "llm_preflight" / "retirement_pr.py",
    ]
    entry = []
    for source in sources:
        nodes = list(ast.walk(ast.parse(source.read_text(encoding="utf-8"))))
        names = {node.attr for node in nodes if isinstance(node, ast.Attribute)}
        names |= {node.id for node in nodes if isinstance(node, ast.Name)}
        assert not direct & names, source.name
        if "paid_run" in names:
            entry.append(source.name)

    assert entry == ["migrate.py", "run.py"]


def test_quick_ignores_replay(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)

    code = _cli(
        monkeypatch,
        "--quick",
        "hi",
        "--models",
        "mock:m",
        "--replay",
        "missing.json",
        "--json",
    )

    assert code == 3
    assert json.loads(capsys.readouterr().out)["benchmark"] == "quick"


@pytest.mark.parametrize("config_present", [True, False], ids=["present", "gone"])
@pytest.mark.parametrize(
    ("limit", "saved", "environment", "refusal"),
    [
        ("max_requests", 2, 50, "exceed max_requests"),
        ("max_estimated_cost_usd", 1e-12, 100, "exceeds max_estimated_cost_usd"),
        ("require_current_pricing", True, False, "pricing coverage is incomplete"),
        ("max_requests", 50, 2, "exceed max_requests"),
    ],
    ids=["requests", "cost", "pricing", "stricter-environment"],
)
def test_replay_env_cannot_raise_a_saved_limit(
    monkeypatch,
    tmp_path,
    capsys,
    config_present,
    limit,
    saved,
    environment,
    refusal,
):
    # No base_url: without the source config, a replay refuses a custom route.
    model = {
        "provider": "mock",
        "model": "m",
        "input_cost_per_million": 1,
        "output_cost_per_million": 1,
    }
    environments = {"ci": {limit: environment}}
    path, result = _replayable(
        tmp_path, monkeypatch, capsys, models=[model], environments=environments
    )
    data = json.loads(result.read_text())
    data["source_config"][limit] = saved
    if limit == "require_current_pricing":  # only a billable model needs a price
        data["models"][0] = {"provider": "openai", "model": "gpt-unlisted"}
    result.write_text(json.dumps(data))
    if not config_present:
        path.unlink()
    sent = []

    def send(*_):
        sent.append(1)
        raise AssertionError("a request was sent")

    monkeypatch.setattr(MockClient, "run", send)
    monkeypatch.setattr(client.OpenAICompatibleClient, "run", send)

    assert _cli(monkeypatch, "--replay", str(result), "--env", "ci") == 2

    assert refusal in capsys.readouterr().err
    assert sent == []


BAD = {"provider": "opnai", "model": "bad"}
GOOD = {"provider": "openai", "model": "gpt-test"}
KEYED = {"base_url": "https://api.example.com/v1"}


def _record_requests(monkeypatch):
    """Every request a run could send, live or mock."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    sent = []

    def send(*args, **kwargs):
        sent.append(1)
        raise AssertionError("a request was sent")

    monkeypatch.setattr(MockClient, "run", send)
    monkeypatch.setattr(client.OpenAICompatibleClient, "run", send)
    monkeypatch.setattr("llm_preflight.transport.open_public_url", send)
    monkeypatch.setattr("urllib.request.urlopen", send)
    return sent


@pytest.mark.parametrize(
    "settings",
    [
        {"models": [BAD, MODEL]},
        {"models": [MODEL, {**BAD, **KEYED}]},
        {"models": [GOOD, BAD]},
        {"models": [BAD, {**BAD, "model": "other", **KEYED}]},
        {"models": [BAD], "discovery": [{"provider": "openai", "limit": 1}]},
    ],
    ids=["first", "last-with-base-url", "after-live", "all", "discovery"],
)
def test_a_run_with_an_unsupported_provider_sends_nothing(
    monkeypatch, tmp_path, capsys, settings
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "benchmark.json").write_text(json.dumps(_config(**settings)))
    sent = _record_requests(monkeypatch)

    assert _cli(monkeypatch, "benchmark.json", "--no-env-file") == 2

    assert "unsupported provider 'opnai'" in capsys.readouterr().err
    assert sent == []
    assert not (tmp_path / "results").exists()


@pytest.mark.parametrize("models", ["opnai:bad,mock:m", "mock:m,opnai:bad"])
def test_a_quick_run_with_an_unsupported_provider_sends_nothing(
    monkeypatch, tmp_path, capsys, models
):
    monkeypatch.chdir(tmp_path)
    sent = _record_requests(monkeypatch)

    code = _cli(monkeypatch, "--quick", "hi", "--models", models, "--no-env-file")

    assert code == 2
    assert "unsupported provider 'opnai'" in capsys.readouterr().err
    assert sent == []
    assert not (tmp_path / "results").exists()


@pytest.mark.parametrize("base_url", [None, KEYED["base_url"]], ids=["null", "set"])
def test_a_replay_with_an_unsupported_provider_sends_nothing(
    monkeypatch, tmp_path, capsys, base_url
):
    _, result = _replayable(tmp_path, monkeypatch, capsys)
    data = json.loads(result.read_text())
    bad = {**BAD, "base_url": base_url}
    data["models"].append(bad)
    data["source_config"]["models"].append(
        {**BAD, **({"base_url": base_url} if base_url else {})}
    )
    result.write_text(json.dumps(data))
    sent = _record_requests(monkeypatch)
    flags = ["--trust-result-routes", "--no-env-file"]

    assert _cli(monkeypatch, "--replay", str(result), *flags) == 2

    assert "unsupported provider 'opnai'" in capsys.readouterr().err
    assert sent == []
    assert list((tmp_path / "results").glob("*.json")) == [result]
    assert not list((tmp_path / "results").glob("*.partial.jsonl"))


def test_a_responses_model_runs_under_any_provider_name(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    sent = []

    def reply(self, prompt, options):
        sent.append(1)
        return MockClient.run(self, prompt, options)

    monkeypatch.setattr(client.OpenAIResponsesClient, "run", reply)
    model = {**BAD, **KEYED, "adapter": "openai_responses"}
    model["api_key_env"] = "OPENAI_API_KEY"  # pragma: allowlist secret

    runner.paid_run(_config(models=[model], repetitions=1), tmp_path)

    assert sent == [1]


NO_ROUTE = {"model": "bad"}
COMPATIBLE = {**NO_ROUTE, "provider": "openai_compatible"}
RESPONSES = {**NO_ROUTE, "provider": "opnai", "adapter": "openai_responses"}
NO_ROUTE_REFUSAL = "model 'bad' requires base_url for provider "


@pytest.mark.parametrize(
    ("settings", "provider"),
    [
        ({"models": [COMPATIBLE, GOOD]}, "openai_compatible"),
        ({"models": [GOOD, COMPATIBLE]}, "openai_compatible"),
        ({"models": [GOOD, NO_ROUTE]}, "openai_compatible"),
        ({"models": [GOOD, {**NO_ROUTE, "base_url": ""}]}, "openai_compatible"),
        ({"models": [GOOD, RESPONSES]}, "opnai"),
        (
            {"models": [NO_ROUTE], "discovery": [{"provider": "openai", "limit": 1}]},
            "openai_compatible",
        ),
    ],
    ids=["first", "last", "no-provider", "empty", "responses", "discovery"],
)
def test_a_run_with_no_base_url_sends_nothing(
    monkeypatch, tmp_path, capsys, settings, provider
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "benchmark.json").write_text(json.dumps(_config(**settings)))
    sent = _record_requests(monkeypatch)

    for flags in ([], ["--dry-run"]):
        assert _cli(monkeypatch, "benchmark.json", "--no-env-file", *flags) == 2
        assert f"{NO_ROUTE_REFUSAL}{provider!r}" in capsys.readouterr().err

    assert sent == []
    assert not (tmp_path / "results").exists()


@pytest.mark.parametrize(
    "models", ["openai_compatible:bad,mock:m", "mock:m,openai_compatible:bad"]
)
def test_a_quick_run_with_no_base_url_sends_nothing(
    monkeypatch, tmp_path, capsys, models
):
    monkeypatch.chdir(tmp_path)
    sent = _record_requests(monkeypatch)

    code = _cli(monkeypatch, "--quick", "hi", "--models", models, "--no-env-file")

    assert code == 2
    assert f"{NO_ROUTE_REFUSAL}'openai_compatible'" in capsys.readouterr().err
    assert sent == []
    assert not (tmp_path / "results").exists()


@pytest.mark.parametrize("provider", ["openai_compatible", "openai"])
def test_a_replay_with_a_null_base_url_stays_refused(
    monkeypatch, tmp_path, capsys, provider
):
    _, result = _replayable(tmp_path, monkeypatch, capsys)
    data = json.loads(result.read_text())
    bad = {"provider": provider, "model": "bad", "base_url": None}
    data["models"].append(bad)
    data["source_config"]["models"].append(bad)
    result.write_text(json.dumps(data))
    sent = _record_requests(monkeypatch)
    flags = ["--trust-result-routes", "--no-env-file"]

    assert _cli(monkeypatch, "--replay", str(result), *flags) == 2

    assert sent == []
    assert list((tmp_path / "results").glob("*.json")) == [result]


def _route(base_url, **model):
    return {
        "provider": "openai_compatible",
        "model": "bad",
        "base_url": base_url,
        **model,
    }


KEY_ENV = {"api_key_env": "OPENAI_API_KEY"}  # pragma: allowlist secret
UNUSABLE = {
    "masked": _route("https://api.example.com/[REDACTED]"),
    "scheme": _route("ftp://api.example.com/v1"),
    "no-host": _route("https:///v1"),
    "empty-default": {"provider": "openai", "model": "bad", "base_url": ""},
    "user-name": _route("https://someone@api.example.com/v1"),
    "private-address": _route("https://10.0.0.1/v1"),
    "loopback": _route("https://127.0.0.1:8000/v1"),
    "localhost": _route("https://LocalHost:8000/v1"),
    "under-localhost": _route("https://api.localhost./v1"),
    "key-over-http": _route("http://api.example.com/v1", **KEY_ENV),
    "header-over-http": _route(
        "http://api.example.com/v1", headers={"Authorization": "x"}
    ),
    "default-key-over-http": {
        "provider": "openai",
        "model": "bad",
        "base_url": "http://api.example.com/v1",
    },
    "bad-port": _route("https://api.example.com:none/v1"),
    "port-too-high": _route("https://api.example.com:70000/v1"),
    "bad-bracket": _route("https://[::1/v1"),
    "trailing-space": _route("https://api.example.com/v1 "),
    "inner-space": _route("https://api.example.com/v 1"),
    "newline": _route("https://api.example.com/v1\n"),
    "control-character": _route("https://api.example.com/v\x7f1"),
    "trailing-no-break-space": _route("https://api.example.com/v1\u00a0"),
    "trailing-wide-space": _route("https://api.example.com/v1\u3000"),
    "trailing-space-in-query": _route("https://api.example.com/v1?q=1\u00a0"),
    "trailing-space-after-host": _route("https://api.example.com\u00a0"),
    "space-in-host": _route("https://api\u00a0x.example.com/v1"),
    "non-ascii-path": _route("https://api.example.com/\u00e9/v1"),
    "no-break-space": _route("https://api.example.com/v\u00a01"),
    "non-ascii-query": _route("https://api.example.com/v1?q=\u00e9"),
    "non-ascii-before-last-fragment": _route("https://api.example.com/v1#\u00e9#x"),
    "non-latin-host": _route("https://\u4f8b\u3048.example/v1"),
    "full-width-host": _route("https://\uff41\uff50\uff49.example.com/v1"),
    "percent-non-latin-host": _route("https://%E4%BE%8B.example/v1"),
    "percent-space-host": _route("https://api%20.example.com/v1"),
    "percent-colon-host": _route("https://api%3Ax.example.com/v1"),
    "empty-host-label": _route("https://api..example.com/v1"),
    "long-host-label": _route(f"https://{'a' * 64}.example.com/v1"),
    "foundry-leading-space": {
        "provider": "foundry",
        "model": "bad",
        "base_url": " https://localhost/openai/v1",
    },
}
UNUSABLE_REFUSAL = "model 'bad' has a base_url that cannot be used: "


def _record_lookups(monkeypatch):
    looked_up = []

    def look_up(*args, **kwargs):
        looked_up.append(args)
        raise OSError("no lookup in tests")

    monkeypatch.setattr("socket.getaddrinfo", look_up)
    return looked_up


@pytest.mark.parametrize("bad", UNUSABLE.values(), ids=UNUSABLE)
@pytest.mark.parametrize("bad_first", [True, False], ids=["first", "last"])
def test_a_run_with_an_unusable_base_url_sends_nothing(
    monkeypatch, tmp_path, capsys, bad, bad_first
):
    monkeypatch.chdir(tmp_path)
    models = [bad, GOOD] if bad_first else [GOOD, bad]
    (tmp_path / "benchmark.json").write_text(json.dumps(_config(models=models)))
    sent = _record_requests(monkeypatch)
    looked_up = _record_lookups(monkeypatch)

    for flags in ([], ["--dry-run"]):
        assert _cli(monkeypatch, "benchmark.json", "--no-env-file", *flags) == 2
        assert UNUSABLE_REFUSAL in capsys.readouterr().err

    assert sent == looked_up == []
    assert not (tmp_path / "results").exists()


@pytest.mark.parametrize(
    "base_url",
    [
        "https://SENTINEL@api.example.com/v1",
        "https://api.example.com:SENTINEL/v1",
        "https://u:SENTINEL@exa\u2100mple.com/v1",  # pragma: allowlist secret
    ],
    ids=["user-name", "bad-port", "invalid-host-character"],
)
def test_an_unusable_base_url_is_never_quoted(monkeypatch, tmp_path, capsys, base_url):
    monkeypatch.chdir(tmp_path)
    config = _config(models=[GOOD, _route(base_url)])
    (tmp_path / "benchmark.json").write_text(json.dumps(config))
    sent = _record_requests(monkeypatch)

    for flags, code in (([], 2), (["--dry-run"], 2), (["--doctor"], 1)):
        assert _cli(monkeypatch, "benchmark.json", "--no-env-file", *flags) == code
        output = "".join(capsys.readouterr())
        assert UNUSABLE_REFUSAL in output
        assert "SENTINEL" not in output

    assert sent == []


def test_a_quick_run_with_an_unusable_base_url_sends_nothing(
    monkeypatch, tmp_path, capsys
):
    # `--quick` cannot set a `base_url`, so a provider's default stands in.
    monkeypatch.chdir(tmp_path)
    sent = _record_requests(monkeypatch)
    monkeypatch.setitem(
        client.PROVIDER_DEFAULTS["xai"], "base_url", "https://localhost/v1"
    )
    models = "mock:m,xai:bad"

    code = _cli(monkeypatch, "--quick", "hi", "--models", models, "--no-env-file")

    assert code == 2
    assert "has a base_url that cannot be used" in capsys.readouterr().err
    assert sent == []
    assert not (tmp_path / "results").exists()


@pytest.mark.parametrize(
    "flags",
    [[], ["--trust-result-routes"], ["--dry-run"]],
    ids=["replay", "trusted", "dry-run"],
)
def test_a_replay_with_a_masked_env_route_sends_nothing(
    monkeypatch, tmp_path, capsys, flags
):
    bad = _route("https://api.example.com/[REDACTED]")
    environments = {"ci": {"models": [MODEL, bad]}}
    _, result = _replayable(tmp_path, monkeypatch, capsys, environments=environments)
    sent = _record_requests(monkeypatch)
    arguments = ["--replay", str(result), "--env", "ci", "--no-env-file", *flags]

    assert _cli(monkeypatch, *arguments) == 2

    assert UNUSABLE_REFUSAL in capsys.readouterr().err
    assert sent == []
    assert list((tmp_path / "results").glob("*.json")) == [result]


@pytest.mark.parametrize(
    "model",
    [
        _route("https://api.example.com/v1", **KEY_ENV),
        _route("https://api.example.com:8443/v1"),
        _route("http://api.example.com/v1"),
        _route("https://name.invalid/v1"),
        _route(" https://api.example.com/v1"),
        _route("https://api.example.com/%C3%A9/v1?q=%C3%A9"),
        _route("https://api.example.com/v1#\u00e9"),
        _route("https://b\u00fccher.example/v1"),
        _route("https://api.example.com./v1"),
        {
            "provider": "foundry",
            "model": "good",
            "base_url": " https://x.services.ai.azure.com/openai/v1",
        },
        {"provider": "openai", "model": "bad"},
        {**MODEL, "base_url": "http://localhost:none"},
    ],
    ids=[
        "https",
        "port",
        "plain-http",
        "unresolved",
        "space",
        "percent-encoded",
        "non-ascii-fragment",
        "latin-host",
        "trailing-dot",
        "foundry-space",
        "default",
        "mock",
    ],
)
def test_a_usable_base_url_still_runs(monkeypatch, tmp_path, capsys, model):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "benchmark.json").write_text(json.dumps(_config(models=[model])))
    _record_requests(monkeypatch)
    looked_up = _record_lookups(monkeypatch)

    assert _cli(monkeypatch, "benchmark.json", "--no-env-file", "--dry-run") == 0

    assert "cannot be used" not in capsys.readouterr().err
    assert looked_up == []
    runner.require_supported_providers({"models": [model]})


@pytest.mark.parametrize("settings", [{}, {"base_url": "http://x.example.com/v1"}])
def test_a_foundry_route_keeps_its_own_message(monkeypatch, tmp_path, capsys, settings):
    monkeypatch.chdir(tmp_path)
    model = {"provider": "foundry", "model": "bad", **settings}
    (tmp_path / "benchmark.json").write_text(json.dumps(_config(models=[model])))
    _record_requests(monkeypatch)

    assert _cli(monkeypatch, "benchmark.json", "--no-env-file", "--doctor") == 1

    output = "".join(capsys.readouterr())
    assert "foundry base_url must be" in output
    assert "cannot be used" not in output


REFUSED_ROUTES = {
    "foundry": "https://x.services.ai.azure.com/models",
    "bedrock": "https://bedrock-runtime.example.com/openai/v1",
}


@pytest.mark.parametrize("flags", [[], ["--dry-run"]], ids=["live", "dry-run"])
@pytest.mark.parametrize("provider", REFUSED_ROUTES)
def test_a_refused_route_after_a_usable_model_sends_nothing(
    monkeypatch, tmp_path, capsys, provider, flags
):
    monkeypatch.chdir(tmp_path)
    refused = _route(REFUSED_ROUTES[provider], provider=provider)
    config = _config(models=[GOOD, refused])
    (tmp_path / "benchmark.json").write_text(json.dumps(config))
    sent = _record_requests(monkeypatch)

    assert _cli(monkeypatch, "benchmark.json", "--no-env-file", *flags) == 2

    assert f"{provider} base_url must be" in capsys.readouterr().err
    assert sent == []
    assert not (tmp_path / "results").exists()


QUOTING_URLS = {
    "bad-port": "http://api.example.com:SENTINEL/openai/v1",
    "invalid-host-character": "http://u:SENTINEL@exa\u2100mple.com/openai/v1",  # pragma: allowlist secret
}


@pytest.mark.parametrize("base_url", QUOTING_URLS.values(), ids=QUOTING_URLS)
@pytest.mark.parametrize("provider", ["foundry", "bedrock"])
def test_an_unusable_route_url_is_never_quoted(
    monkeypatch, tmp_path, capsys, provider, base_url
):
    monkeypatch.chdir(tmp_path)
    config = _config(models=[GOOD, _route(base_url, provider=provider)])
    (tmp_path / "benchmark.json").write_text(json.dumps(config))
    sent = _record_requests(monkeypatch)

    for flags, code in (([], 2), (["--dry-run"], 2), (["--doctor"], 1)):
        assert _cli(monkeypatch, "benchmark.json", "--no-env-file", *flags) == code
        output = "".join(capsys.readouterr())
        assert UNUSABLE_REFUSAL in output
        assert "SENTINEL" not in output

    assert sent == []


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.example.com:SENTINEL/openai/v1",
        "https://u:SENTINEL@exa\u2100mple.com/openai/v1",  # pragma: allowlist secret
        "https://api.example.com/SENTINEL /openai/v1",
    ],
    ids=["bad-port", "invalid-host-character", "space"],
)
def test_an_unusable_discovery_url_is_never_quoted(
    monkeypatch, tmp_path, capsys, base_url
):
    monkeypatch.chdir(tmp_path)
    source = {"provider": "openai_compatible", "base_url": base_url, "limit": 1}
    config = _config(models=[GOOD], discovery=[source])
    (tmp_path / "benchmark.json").write_text(json.dumps(config))
    sent = _record_requests(monkeypatch)
    _record_lookups(monkeypatch)

    for flags, code in (
        ([], 2),
        (["--dry-run"], 2),
        (["--doctor"], 1),
        (["--catalog"], 2),
    ):
        assert _cli(monkeypatch, "benchmark.json", "--no-env-file", *flags) == code
        output = "".join(capsys.readouterr())
        assert "base_url that cannot be used: it is not a valid URL" in output
        assert "SENTINEL" not in output

    assert sent == []


@pytest.mark.parametrize("where", ["current", "saved"])
def test_replay_never_drops_duplicate_request_caps(
    monkeypatch, tmp_path, capsys, where
):
    path, result = _replayable(tmp_path, monkeypatch, capsys)
    repeated = '"max_requests":1,"max_requests":100,'
    if where == "current":
        path.write_text("{" + repeated + path.read_text()[1:])
    else:
        saved = json.dumps(json.loads(result.read_text()))
        result.write_text(
            saved.replace('"source_config": {', '"source_config": {' + repeated)
        )
    assert _cli(monkeypatch, "--replay", str(result), "--dry-run") == 2
    assert "duplicate config key 'max_requests'" in capsys.readouterr().err
