import json
import os
import signal
import sys
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from llm_preflight import canary, cli, runner
from llm_preflight import plan as planning
from llm_preflight.config import load_config, load_prepared_config
from llm_preflight.retirements import retirement_report, today_utc

MARKER = "ÜBER-ß-secret-marker"
BODY = {"labels": ["a", "b"], "note": MARKER}


def dumps(value):
    return json.dumps(value, ensure_ascii=False)


class Behaviour:
    """What the stubbed provider answers; changed between runs to inject drift."""

    def __init__(self):
        self.text = dumps(BODY)
        self.latency = 1.0
        self.input_tokens = 100
        self.output_tokens = 40
        self.model = "snapshot-1"
        self.error = None
        self.requests = 0
        self.texts = None


@pytest.fixture
def provider(monkeypatch):
    behaviour = Behaviour()

    class Client:
        model = {"base_url": "https://example.test/v1"}  # noqa: RUF012

        def run(self, prompt, options):
            index = behaviour.requests
            behaviour.requests += 1
            if behaviour.error:
                raise RuntimeError(behaviour.error)
            texts = behaviour.texts
            text = texts[index % len(texts)] if texts else behaviour.text
            return {
                "ok": True,
                "latency_seconds": behaviour.latency,
                "ttft_seconds": 0.1,
                "output_tokens_per_second": 2,
                "input_tokens": behaviour.input_tokens,
                "output_tokens": behaviour.output_tokens,
                "response_chars": len(text),
                "response": text,
                "error": None,
                "observed_model": behaviour.model,
            }

    monkeypatch.setattr(runner, "create_client", lambda model, timeout: Client())
    return behaviour


def make_config(tmp_path, provider_name="openai_compatible", **extra):
    model = {
        "provider": provider_name,
        "model": "m",
        "input_cost_per_million": 1,
        "output_cost_per_million": 1,
    }
    if provider_name == "mock":
        model["response"] = dumps(BODY)
    else:
        model["base_url"] = "https://example.test/v1"
    config = {
        "prompt": "Reply with JSON",
        "validation": {"json_set": {"key": "labels", "expected": ["a", "b"]}},
        "models": [model],
        "repetitions": 5,
        "warmups": 0,
        "max_requests": 12,
        "max_estimated_cost_usd": 0.01,
        **extra,
    }
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config))
    return path


def invoke(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "canary", *argv])
    code = 0
    try:
        cli.main()
    except SystemExit as exit_:
        code = exit_.code
    return code, capsys.readouterr()


@pytest.fixture
def canary_env(tmp_path, monkeypatch, capsys, provider):
    config = make_config(tmp_path)
    env = SimpleNamespace(
        config=config,
        approval=tmp_path / "approval.json",
        ledger=tmp_path / "ledger.json",
        baseline=tmp_path / "baseline.json",
        out=tmp_path / "results",
        started=False,
    )
    expiry = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    code, _ = invoke(
        monkeypatch,
        capsys,
        "approve",
        str(config),
        "--approval",
        str(env.approval),
        "--period-ceiling-usd",
        "0.5",
        "--period-max-requests",
        "1000",
        "--note",
        "Reviewed.",
        "--expires-at",
        expiry,
    )
    assert code == 0

    def run(*extra, ci=True, fingerprint=None):
        args = [
            "run",
            str(env.config),
            "--baseline",
            str(env.baseline),
            "--approval",
            str(env.approval),
            "--ledger",
            str(env.ledger),
            "--no-env-file",
            "--output-dir",
            str(env.out),
            "--format",
            "json",
            *extra,
        ]
        if not env.started:
            args.append("--start-ledger")
            env.started = True
        if ci:
            args.append("--ci")
        if fingerprint:
            args += ["--fingerprint-out", str(fingerprint), "--replace"]
        return invoke(monkeypatch, capsys, *args)

    env.run = run
    env.invoke = lambda *a: invoke(monkeypatch, capsys, *a)
    seed = tmp_path / "seed.json"
    code, captured = run(fingerprint=seed)
    assert code == 3
    assert "no baseline yet" in captured.out
    code, _ = env.invoke("accept", str(seed), "--baseline", str(env.baseline))
    assert code == 0
    return env


def report_of(captured):
    return json.loads(captured.out)


def changed_fields(captured):
    return {change["field"] for change in report_of(captured)["changes"]}


def test_unchanged_behaviour_is_stable(canary_env):
    code, captured = canary_env.run()

    assert code == 0
    assert report_of(captured)["verdict"] == "stable"


def test_dropped_schema_field_is_drift(canary_env, provider):
    provider.text = dumps({"labels": ["a", "b"]})

    code, captured = canary_env.run()

    assert code == 1
    assert "keys" in changed_fields(captured)


def test_added_fences_is_drift(canary_env, provider):
    provider.text = "```json\n" + dumps(BODY) + "\n```"

    code, captured = canary_env.run()

    assert code == 1
    assert "fenced_rate" in changed_fields(captured)


def test_label_set_change_is_drift(canary_env, provider):
    provider.text = dumps({**BODY, "labels": ["a", "c"]})

    code, captured = canary_env.run()

    assert code == 1
    assert "labels" in changed_fields(captured)


def test_latency_band_move_is_drift(canary_env, provider):
    provider.latency = 3.0

    code, captured = canary_env.run()

    assert code == 1
    assert changed_fields(captured) == {"latency_p50_seconds"}


def test_token_band_move_is_drift(canary_env, provider):
    provider.output_tokens = 120
    provider.input_tokens = 300

    code, captured = canary_env.run()

    assert code == 1
    assert changed_fields(captured) == {"output_tokens_p50", "input_tokens_p50"}


def test_observed_model_change_is_drift(canary_env, provider):
    provider.model = "snapshot-2"

    code, captured = canary_env.run()

    assert code == 1
    assert changed_fields(captured) == {"observed_model"}


def test_noise_within_tolerance_is_stable(canary_env, provider):
    provider.texts = [dumps(BODY)] * 4 + [json.dumps({"labels": ["a"]})]
    provider.latency = 1.5

    code, captured = canary_env.run()

    assert code == 0, captured.out
    assert report_of(captured)["verdict"] == "stable"


def test_provider_errors_are_inconclusive_not_drift(canary_env, provider):
    provider.error = "connection reset"

    code, captured = canary_env.run()

    assert code == 3
    assert report_of(captured)["verdict"] == "inconclusive"
    assert report_of(captured)["changes"] == []


def test_incomparable_contract_is_inconclusive_and_sends_nothing(canary_env, provider):
    config = json.loads(canary_env.config.read_text())
    config["validation"] = {"json_set": {"key": "labels", "expected": ["a"]}}
    canary_env.config.write_text(json.dumps(config))
    before = provider.requests

    code, captured = canary_env.run()

    assert code == 3
    assert report_of(captured)["verdict"] == "inconclusive"
    assert provider.requests == before


def test_no_approval_sends_no_request(tmp_path, monkeypatch, capsys, provider):
    config = make_config(tmp_path)

    code, captured = invoke(
        monkeypatch,
        capsys,
        "run",
        str(config),
        "--baseline",
        str(tmp_path / "b.json"),
        "--fingerprint-out",
        str(tmp_path / "f.json"),
        "--no-env-file",
        "--ci",
    )

    assert code == 3
    assert "no standing approval" in captured.out
    assert provider.requests == 0
    assert not (tmp_path / "f.json").exists()


@pytest.mark.usefixtures("own_results")
def test_missing_ledger_and_voided_approval_send_no_request(
    canary_env, provider, monkeypatch, capsys
):
    before = provider.requests
    canary_env.ledger.unlink()
    code, captured = invoke(
        monkeypatch,
        capsys,
        "run",
        str(canary_env.config),
        "--baseline",
        str(canary_env.baseline),
        "--approval",
        str(canary_env.approval),
        "--ledger",
        str(canary_env.ledger),
        "--no-env-file",
        "--ci",
    )
    assert code == 3
    assert "--start-ledger" in captured.out
    config = json.loads(canary_env.config.read_text())
    config["repetitions"] = 6
    canary_env.config.write_text(json.dumps(config))

    code, captured = canary_env.run()

    assert code == 3
    assert "mismatch" in captured.out
    assert provider.requests == before


def test_a_run_over_the_ledger_is_refused(canary_env, provider):
    runs = json.loads(canary_env.approval.read_text())["bounds"]["period_max_runs"]
    ledger = json.loads(canary_env.ledger.read_text())
    used = next(iter(ledger["months"].values()))["runs"]
    for _ in range(runs - used):
        assert canary_env.run()[0] == 0
    before = provider.requests

    code, captured = canary_env.run()

    assert code == 3
    assert "spend bound is used up" in captured.out
    assert provider.requests == before


def test_report_contains_no_response_or_prompt_text(canary_env, provider):
    provider.text = dumps({"labels": ["a", "c"], "note": MARKER})
    for fmt in ("json", "markdown", "text"):
        _code, captured = canary_env.run("--format", fmt)
        assert MARKER not in captured.out + captured.err
        assert "Reply with JSON" not in captured.out
    fingerprint = canary_env.baseline.parent / "now.json"
    canary_env.run(fingerprint=fingerprint)
    assert MARKER not in fingerprint.read_text()
    assert "Reply with JSON" not in fingerprint.read_text()
    assert MARKER not in "".join(p.read_text() for p in canary_env.out.glob("*.json"))


def test_observer_leaves_result_identical(tmp_path, provider):
    config = load_config(make_config(tmp_path))
    seen = []

    def observer(model, case_id, evaluator, sample):
        seen.append(sample.get("response"))
        sample["response"] = "tampered"
        sample["ok"] = False

    plain = runner.run_benchmark(json.loads(json.dumps(config)))
    watched = runner.run_benchmark(
        json.loads(json.dumps(config)), observe_sample=observer
    )

    assert len(seen) == 5
    assert all(text and MARKER in text for text in seen)
    assert plain["decision"] == watched["decision"]
    assert plain["models"][0]["samples"] == watched["models"][0]["samples"]
    assert plain["models"][0]["summary"] == watched["models"][0]["summary"]


def test_observer_sees_profile_cases(tmp_path, provider):
    config = load_config(make_config(tmp_path))
    config.pop("prompt")
    config["validation"] = {}
    config["profiles"] = []
    observer = canary.Observer(config["models"])

    runner.run_benchmark(
        {**config, "prompt": "p", "validation": {"json_object": True}},
        observe_sample=observer,
    )

    records = observer.records["openai_compatible/m"]["prompt"]
    assert len(records) == 5
    assert {record["format"] for record in records} == {"json_object"}


def test_mock_only_config_runs_without_approval(tmp_path, monkeypatch, capsys):
    config = make_config(tmp_path, "mock")
    base = tmp_path / "base.json"
    seed = tmp_path / "seed.json"
    args = ["run", str(config), "--no-env-file", "--output-dir", str(tmp_path / "r")]
    code, _ = invoke(
        monkeypatch,
        capsys,
        *args,
        "--baseline",
        str(base),
        "--fingerprint-out",
        str(seed),
    )
    assert code == 0
    assert seed.exists()
    invoke(monkeypatch, capsys, "accept", str(seed), "--baseline", str(base))

    code, captured = invoke(
        monkeypatch, capsys, *args, "--baseline", str(base), "--ci", "--format", "json"
    )

    assert code == 0
    assert report_of(captured)["verdict"] == "stable"


def test_report_shows_run_day_status_as_structure(canary_env):
    _code, captured = canary_env.run()

    assert set(report_of(captured)["status"]) == {"pricing_coverage", "retirements"}


def test_text_report_shows_run_day_status_as_readable_lines(canary_env):
    _code, captured = canary_env.run("--format", "text")
    status = report_of(canary_env.run("--format", "json")[1])["status"]

    lines = captured.out.splitlines()
    assert not any("{" in line or "[" in line for line in lines)
    assert any(line.startswith("  run-day pricing: ") for line in lines)
    assert any(line.startswith("  run-day retirements: ") for line in lines)
    for entry in status["pricing_coverage"]["models"]:
        assert any(
            f"{entry['provider']}/{entry['model']}: {entry['status']}" in line
            for line in lines
        )
    for entry in status["retirements"]["models"]:
        assert any(
            f"{entry['provider']}/{entry['model']}: {entry['status']}" in line
            for line in lines
        )


def test_json_report_keeps_run_day_status_unchanged(canary_env):
    status = report_of(canary_env.run("--format", "json")[1])["status"]

    plan = planning.dry_run_plan(
        load_prepared_config(canary_env.config), None, today=today_utc()
    )
    assert status == {key: plan[key] for key in ("pricing_coverage", "retirements")}


def test_text_status_keeps_retirement_and_pricing_facts():
    retirements = retirement_report(
        [{"provider": "anthropic", "model": "claude-opus-4-1-20250805"}],
        date(2026, 12, 3),
    )
    pricing = {
        "summary": {"priced": 0, "exempt": 1},
        "models": [
            {
                "provider": "mock",
                "model": "m",
                "status": "priced",
                "pricing_exempt": True,
            },
            {
                "provider": "x",
                "model": "y",
                "status": "stale",
                "remediation": "refresh the price",
            },
        ],
    }
    report = canary.with_status(
        canary.blocked_report("r"),
        {"pricing_coverage": pricing, "retirements": retirements},
    )

    out = canary.format_report(report, "text")

    assert "run-day pricing mock/m: exempt" in out
    assert "run-day pricing x/y: stale (refresh the price)" in out
    assert "retired on 2026-08-05" in out
    assert "claude-opus-4-8" in out


def test_exit_codes_0_1_3_and_usage_2(canary_env, provider, tmp_path):
    fingerprint = tmp_path / "now.json"
    canary_env.run(fingerprint=fingerprint)
    code, _ = canary_env.invoke("compare", str(canary_env.baseline), str(fingerprint))
    assert code == 0

    provider.model = "snapshot-2"
    drifted = tmp_path / "drifted.json"
    canary_env.run(fingerprint=drifted)
    code, _ = canary_env.invoke("compare", str(canary_env.baseline), str(drifted))
    assert code == 1

    other = json.loads(drifted.read_text())
    other["contract"]["contract_sha256"] = "0" * 64
    drifted.write_text(json.dumps(other))
    code, _ = canary_env.invoke("compare", str(canary_env.baseline), str(drifted))
    assert code == 3

    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    code, captured = canary_env.invoke("compare", str(canary_env.baseline), str(bad))
    assert code == 2
    assert "not a supported canary fingerprint" in captured.err


def test_accept_refuses_to_overwrite_without_replace(canary_env, tmp_path):
    seed = tmp_path / "seed.json"

    code, captured = canary_env.invoke(
        "accept", str(seed), "--baseline", str(canary_env.baseline)
    )
    assert code == 2

    seed.write_text(canary_env.baseline.read_text())
    code, captured = canary_env.invoke(
        "accept", str(seed), "--baseline", str(canary_env.baseline)
    )
    assert code == 2
    assert "--replace" in captured.err
    code, _ = canary_env.invoke(
        "accept", str(seed), "--baseline", str(canary_env.baseline), "--replace"
    )
    assert code == 0


def test_empty_responses_and_unicode_keys_shape_without_text():
    evaluator = {"type": "json_object"}
    assert canary.shape("  ", evaluator)["format"] == "empty"
    assert canary.shape("plain words", evaluator)["format"] == "text"
    assert canary.shape("42", evaluator)["format"] == "json_scalar"
    nested = canary.shape('{"clé": {"ключ": 1}, "ok": [{"x": 2}]}', evaluator)
    assert nested["keys"] == ["clé", "clé.ключ", "ok", "ok[].x"]
    fenced = canary.shape('Sure:\n```json\n{"a": 1}\n```', evaluator)
    assert fenced["fenced"]
    assert fenced["keys"] == ["a"]
    allowed = {"type": "allowed_values", "values": ["billing"]}
    assert canary.shape("Billing", allowed)["labels"] == ["billing"]
    nested_allowed = {"type": "all", "evaluators": [{**allowed, "values": ["a"]}]}
    assert canary.shape("other", nested_allowed)["labels"] == [canary.UNDECLARED]


def test_baseline_tolerance_can_widen_a_band_and_rejects_unknown_keys(
    canary_env, provider
):
    provider.latency = 3.0
    base = json.loads(canary_env.baseline.read_text())
    base["tolerance"]["latency_ratio"] = 4.0
    canary_env.baseline.write_text(json.dumps(base))

    code, captured = canary_env.run()

    assert code == 0, captured.out
    base["tolerance"]["bogus"] = 1
    canary_env.baseline.write_text(json.dumps(base))
    code, captured = canary_env.run()
    assert code == 2
    assert "unknown" in captured.err


@pytest.mark.parametrize(
    "damage",
    [
        lambda route: route["cases"]["prompt"].pop("valid_rate"),
        lambda route: route.pop("observed_model"),
        lambda route: route.pop("verdict"),
        lambda route: route["cases"]["prompt"].update(keys="x"),
        lambda route: route["cases"]["prompt"].update(ok=99),
        lambda route: route["cases"]["prompt"].pop("format"),
        lambda route: route["cases"]["prompt"].pop("latency_p50_seconds"),
        lambda route: route["cases"]["prompt"].pop("input_tokens_p50"),
        lambda route: route["cases"]["prompt"].pop("output_tokens_p50"),
    ],
)
def test_malformed_baseline_exits_2_before_any_request(
    canary_env, provider, tmp_path, damage
):
    base = json.loads(canary_env.baseline.read_text())
    damage(base["routes"]["openai_compatible/m"])
    canary_env.baseline.write_text(json.dumps(base))
    before = provider.requests

    code, captured = canary_env.run()
    assert code == 2
    assert "malformed" in captured.err
    code, captured = canary_env.invoke(
        "compare", str(canary_env.baseline), str(canary_env.baseline)
    )
    assert code == 2
    assert "malformed" in captured.err
    assert provider.requests == before


def test_deeply_nested_arrays_shape_without_crashing():
    evaluator = {"type": "json_object"}
    for depth in (50, 900, 2000):
        text = "[" * depth + "]" * depth
        shaped = canary.shape(text, evaluator)
        assert shaped["format"] in {"json_array", "text"}
        assert shaped["keys"] == []
    nested = '{"a":' + "[" * 900 + "]" * 900 + "}"
    assert canary.shape(nested, evaluator)["keys"] == ["a"]
    deep_labels = {"type": "json_set", "key": "k", "expected": [1]}
    wrapped = '{"k":[' + "[" * 900 + "]" * 900 + "]}"
    assert canary.shape(wrapped, deep_labels)["labels"]


def test_run_with_deeply_nested_responses_is_stable_against_its_own_baseline(
    canary_env, provider, tmp_path
):
    provider.text = "[" * 2000 + "]" * 2000
    seed = tmp_path / "deep.json"
    assert canary_env.run(fingerprint=seed)[0] == 1
    canary_env.invoke(
        "accept", str(seed), "--baseline", str(canary_env.baseline), "--replace"
    )

    code, captured = canary_env.run()

    assert code == 0, captured.out
    assert report_of(captured)["verdict"] == "stable"


def test_existing_fingerprint_without_replace_spends_nothing(canary_env, provider):
    ledger = canary_env.ledger.read_text()
    before = provider.requests
    out = canary_env.baseline.parent / "taken.json"
    out.write_text("{}")

    code, captured = canary_env.invoke(
        "run",
        str(canary_env.config),
        "--baseline",
        str(canary_env.baseline),
        "--approval",
        str(canary_env.approval),
        "--ledger",
        str(canary_env.ledger),
        "--no-env-file",
        "--fingerprint-out",
        str(out),
        "--ci",
    )

    assert code == 2
    assert "--replace" in captured.err
    assert canary_env.ledger.read_text() == ledger
    assert provider.requests == before


def test_case_with_no_successful_request_is_inconclusive_in_compare(
    canary_env, tmp_path
):
    base = json.loads(canary_env.baseline.read_text())
    broken = json.loads(canary_env.baseline.read_text())
    case = broken["routes"]["openai_compatible/m"]["cases"]["prompt"]
    case.update(ok=0, valid_rate=None, fenced_rate=None, format=None)
    path = tmp_path / "broken.json"
    path.write_text(json.dumps(broken))
    base["tolerance"]["min_ok_rate"] = 0
    canary_env.baseline.write_text(json.dumps(base))

    code, captured = canary_env.invoke(
        "compare", str(canary_env.baseline), str(path), "--format", "json"
    )

    assert code == 3
    assert json.loads(captured.out)["verdict"] == "inconclusive"


@pytest.mark.parametrize(
    ("base", "now", "ratio", "change", "moved"),
    [
        (1.0, 2.0, 2.0, 0.0, True),
        (1.0, 1.9, 2.0, 0.0, False),
        (2.0, 1.0, 2.0, 0.0, True),
        (1.0, 2.0, 2.0, 1.0, True),
        (1.0, 2.0, 2.0, 1.1, False),
        (0.0, 1.0, 2.0, 0.0, True),
        (None, None, 2.0, 0.0, False),
        (None, 1.0, 2.0, 0.0, True),
    ],
)
def test_moved_is_inclusive_at_the_exact_ratio_and_change_boundary(
    base, now, ratio, change, moved
):
    assert canary._moved(base, now, ratio, change) is moved


def test_canary_ignores_the_overlay(canary_env, tmp_path, monkeypatch):
    # An overlay price could understate the maximum cost an approval binds, so
    # canary does not read the file at all: even a broken one changes nothing.
    overlay = tmp_path / ".llm-preflight" / "models.json"
    overlay.parent.mkdir()
    overlay.write_text("{")
    monkeypatch.chdir(tmp_path)

    code, captured = canary_env.run()

    assert code == 0, captured.err


def _paid_run_argv(tmp_path, config):
    return [
        "run",
        str(config),
        "--baseline",
        str(tmp_path / "baseline.json"),
        "--approval",
        str(tmp_path / "approval.json"),
        "--ledger",
        str(tmp_path / "ledger.json"),
        "--no-env-file",
        "--output-dir",
        str(tmp_path / "results"),
        "--ci",
    ]


def test_locked_result_folder_uses_no_monthly_run(canary_env, provider):
    ledger = canary_env.ledger.read_text()
    before = provider.requests

    with runner.benchmark_run_lock(canary_env.out):
        code, captured = canary_env.run()

    assert code == 2
    assert "already running" in captured.err
    assert canary_env.ledger.read_text() == ledger
    assert provider.requests == before


def test_failing_fixture_uses_no_monthly_run(tmp_path, monkeypatch, capsys, provider):
    wrong = dumps({"labels": ["c"]})
    config = make_config(
        tmp_path,
        validation_fixtures=[
            {"name": "good", "response": wrong, "expect": "pass"},
            {"name": "bad", "response": wrong, "expect": "fail"},
        ],
    )
    expiry = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    code, captured = invoke(
        monkeypatch,
        capsys,
        "approve",
        str(config),
        "--approval",
        str(tmp_path / "approval.json"),
        "--period-ceiling-usd",
        "0.5",
        "--period-max-requests",
        "1000",
        "--note",
        "Reviewed.",
        "--expires-at",
        expiry,
    )
    assert code == 0, captured.err

    code, captured = invoke(
        monkeypatch,
        capsys,
        *_paid_run_argv(tmp_path, config),
        "--start-ledger",
        "--fingerprint-out",
        str(tmp_path / "seed.json"),
    )

    assert code == 2
    assert "validation fixtures failed" in captured.err
    assert not (tmp_path / "ledger.json").exists()
    assert provider.requests == 0


def test_refused_run_with_a_failing_fixture_stays_inconclusive(
    tmp_path, monkeypatch, capsys, provider
):
    wrong = dumps({"labels": ["c"]})
    config = make_config(
        tmp_path,
        validation_fixtures=[
            {"name": "good", "response": wrong, "expect": "pass"},
            {"name": "bad", "response": wrong, "expect": "fail"},
        ],
    )
    argv = [
        "run",
        str(config),
        "--baseline",
        str(tmp_path / "baseline.json"),
        "--fingerprint-out",
        str(tmp_path / "seed.json"),
        "--no-env-file",
        "--ci",
    ]

    code, captured = invoke(monkeypatch, capsys, *argv)

    assert code == 3, captured.err
    assert "no standing approval" in captured.out
    assert provider.requests == 0


@pytest.mark.parametrize(
    ("text", "kind", "fenced"),
    [
        (dumps({"code": "```json\n[1]\n```"}), "json_object", False),
        (dumps({"code": "use ``` to fence"}), "json_object", False),
        (dumps(["```\nx\n```"]), "json_array", False),
        ("```json\n" + dumps({"code": 1}) + "\n```", "json_object", True),
        ("```json\nnot json\n```", "text", True),
        ("``` never closed", "text", True),
    ],
)
def test_shape_reads_the_whole_reply_as_json_first(text, kind, fenced):
    shaped = canary.shape(text, {"type": "json_set", "key": "k", "expected": []})

    assert (shaped["format"], shaped["fenced"]) == (kind, fenced)


def _named_config(tmp_path, *names, **extra):
    """One entry per name, all with the same provider and model."""
    path = make_config(tmp_path, max_requests=30, **extra)
    config = json.loads(path.read_text())
    (model,) = config["models"]
    config["models"] = [{**model, "name": name} for name in names]
    path.write_text(json.dumps(config))
    return path


def _baseline(tmp_path, monkeypatch, capsys, config):
    """Seed and accept a baseline with mock entries; the run's arguments."""
    baseline = tmp_path / "base.json"
    seed = tmp_path / "seed.json"
    args = ["run", str(config), "--no-env-file", "--output-dir", str(tmp_path / "r")]
    args += ["--baseline", str(baseline)]
    invoke(monkeypatch, capsys, *args, "--fingerprint-out", str(seed))
    invoke(monkeypatch, capsys, "accept", str(seed), "--baseline", str(baseline))
    return [*args, "--ci", "--format", "json"]


def test_entries_sharing_a_model_keep_separate_routes(
    tmp_path, monkeypatch, capsys, provider
):
    config = make_config(tmp_path, "mock", max_requests=30, validation={})
    data = json.loads(config.read_text())
    (model,) = data["models"]
    data["models"] = [{**model, "name": "one"}, {**model, "name": "two"}]
    config.write_text(json.dumps(data))
    args = _baseline(tmp_path, monkeypatch, capsys, config)
    # Five requests per entry: only the first entry now answers in plain text.
    provider.texts = ["plain text"] * 5 + [dumps(BODY)] * 5

    code, captured = invoke(monkeypatch, capsys, *args)

    assert (code, report_of(captured)["verdict"]) == (1, "drift")
    routes = {change["route"] for change in report_of(captured)["changes"]}
    assert routes == {"mock/m (one)"}


def test_a_single_named_entry_keeps_its_route_key(tmp_path, monkeypatch, capsys):
    config = make_config(tmp_path, "mock")
    args = _baseline(tmp_path, monkeypatch, capsys, config)
    data = json.loads(config.read_text())
    data["models"][0]["name"] = "primary"
    config.write_text(json.dumps(data))

    code, captured = invoke(monkeypatch, capsys, *args)

    assert (code, report_of(captured)["verdict"]) == (0, "stable")
    assert list(json.loads((tmp_path / "base.json").read_text())["routes"]) == [
        "mock/m"
    ]


def test_merged_baseline_is_inconclusive(tmp_path, monkeypatch, capsys):
    config = make_config(tmp_path, "mock", max_requests=30)
    data = json.loads(config.read_text())
    (model,) = data["models"]
    data["models"] = [{**model, "name": "one"}, {**model, "name": "two"}]
    config.write_text(json.dumps(data))
    args = _baseline(tmp_path, monkeypatch, capsys, config)
    baseline = tmp_path / "base.json"
    merged = json.loads(baseline.read_text())
    merged["routes"] = {"mock/m": merged["routes"]["mock/m (one)"]}
    baseline.write_text(json.dumps(merged))

    code, captured = invoke(monkeypatch, capsys, *args)

    assert (code, report_of(captured)["verdict"]) == (3, "inconclusive")


def test_names_equal_after_redaction_stop_before_any_request(
    tmp_path, monkeypatch, capsys, provider
):
    config = _named_config(
        tmp_path, "sk-proj-aaaaaaaaaaaaaaaa", "sk-proj-bbbbbbbbbbbbbbbb"
    )
    expiry = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    approval = str(tmp_path / "approval.json")
    bounds = ["--period-ceiling-usd", "0.5", "--period-max-requests", "1000"]
    bounds += ["--note", "Reviewed.", "--expires-at", expiry]
    invoke(
        monkeypatch,
        capsys,
        "approve",
        str(config),
        "--approval",
        approval,
        *bounds,
    )

    code, captured = invoke(
        monkeypatch,
        capsys,
        *_paid_run_argv(tmp_path, config),
        "--start-ledger",
        "--fingerprint-out",
        str(tmp_path / "seed.json"),
    )

    assert code == 2
    assert "same canary route name" in captured.err
    assert "sk-proj" not in captured.err
    assert provider.requests == 0
    assert not (tmp_path / "ledger.json").exists()


def test_approve_refuses_a_plan_over_the_request_limit(tmp_path, monkeypatch, capsys):
    config = make_config(tmp_path, max_requests=1)
    approval = tmp_path / "approval.json"
    expiry = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()

    code, captured = invoke(
        monkeypatch,
        capsys,
        "approve",
        str(config),
        "--approval",
        str(approval),
        "--period-ceiling-usd",
        "0.5",
        "--period-max-requests",
        "1000",
        "--note",
        "Reviewed.",
        "--expires-at",
        expiry,
    )

    assert code == 2
    assert "exceed max_requests 1" in captured.err
    assert not approval.exists()


def _refuse_save(result, output_dir):
    raise OSError("disk full")


def test_failed_save_prints_result(canary_env, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "save_result", _refuse_save)
    out = tmp_path / "fingerprint.json"

    code, captured = canary_env.run(fingerprint=out)

    assert code == 2
    assert len(json.loads(captured.out)["models"][0]["samples"]) == 5
    assert "disk full" in captured.err and ".partial.jsonl" in captured.err
    assert not out.exists()


def test_stopped_canary_writes_no_fingerprint(
    canary_env, provider, tmp_path, monkeypatch
):
    real = runner.create_client

    def interrupting(model, timeout):
        client = real(model, timeout)
        reply = client.run

        def run(prompt, options):
            os.kill(os.getpid(), signal.SIGINT)
            assert client.stop.wait(5)
            return reply(prompt, options)

        client.run = run
        return client

    monkeypatch.setattr(runner, "create_client", interrupting)
    out = tmp_path / "fingerprint.json"

    code, captured = canary_env.run(fingerprint=out)

    assert code == 130
    assert not out.exists()
    assert "Saved the partial result to" in captured.err
    (saved,) = [
        data
        for path in canary_env.out.glob("*.json")
        if "cancelled" in (data := json.loads(path.read_text()))
    ]
    assert saved["cancelled"]["finished"] == 1


def test_stale_price_uses_no_monthly_run(tmp_path, monkeypatch, capsys, provider):
    config = make_config(tmp_path, require_current_pricing=True)
    loaded = json.loads(config.read_text())
    loaded["models"][0]["pricing_metadata"] = {
        "source": "test",
        "as_of": today_utc().isoformat(),
    }
    config.write_text(json.dumps(loaded))
    expiry = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    code, captured = invoke(
        monkeypatch,
        capsys,
        "approve",
        str(config),
        "--approval",
        str(tmp_path / "approval.json"),
        "--period-ceiling-usd",
        "0.5",
        "--period-max-requests",
        "1000",
        "--note",
        "Reviewed.",
        "--expires-at",
        expiry,
    )
    assert code == 0, captured.err
    monkeypatch.setattr(
        planning,
        "pricing_coverage_report",
        lambda *args, **kwargs: {"enforcement_ok": False, "models": []},
    )

    code, captured = invoke(
        monkeypatch,
        capsys,
        *_paid_run_argv(tmp_path, config),
        "--start-ledger",
        "--fingerprint-out",
        str(tmp_path / "seed.json"),
    )

    assert code == 2
    assert "pricing coverage is incomplete" in captured.err
    assert not (tmp_path / "ledger.json").exists()
    assert provider.requests == 0


@pytest.mark.parametrize("target", ["folder", "file/fingerprint.json", "link"])
def test_unwritable_fingerprint_sends_no_request(
    canary_env, provider, tmp_path, target
):
    (tmp_path / "folder").mkdir()
    (tmp_path / "file").write_text("")
    (tmp_path / "link").symlink_to(tmp_path / "elsewhere.json")
    ledger = canary_env.ledger.read_text()
    before = provider.requests

    code, captured = canary_env.run(fingerprint=tmp_path / target)

    assert code == 2
    assert "cannot write --fingerprint-out" in captured.err
    assert provider.requests == before
    assert canary_env.ledger.read_text() == ledger


def test_shape_reads_an_unclosed_fence_in_linear_time(assert_linear_time):
    assert_linear_time(
        lambda text: canary.shape(text, {"type": "json_object"}),
        lambda size: "```" + " " * size,
        40_000,
    )


def test_approve_takes_the_tests_from_the_config_profiles(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    config = make_config(
        tmp_path,
        prompts=[{"name": "ask", "prompt": "Reply with JSON"}],
        profiles=["ask"],
    )
    settings = json.loads(config.read_text())
    del settings["prompt"]
    config.write_text(json.dumps(settings))
    expiry = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()

    code, captured = invoke(
        monkeypatch,
        capsys,
        "approve",
        str(config),
        "--approval",
        str(tmp_path / "approval.json"),
        "--period-ceiling-usd",
        "0.5",
        "--period-max-requests",
        "10",
        "--note",
        "Reviewed.",
        "--expires-at",
        expiry,
    )

    assert code == 0, captured.err
    assert "Tests: ask" in captured.out
