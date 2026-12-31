import copy
import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from llm_preflight import (
    attestation,
    cli,
    clock,
    gate_explanations,
    model_data,
    pricing,
    runner,
)
from llm_preflight import config as settings
from llm_preflight.catalog import resolve_models
from llm_preflight.commands import common
from llm_preflight.commands import run as run_command
from llm_preflight.config import load_config
from llm_preflight.contracts import provenance, selection_fingerprint, value_fingerprint
from llm_preflight.decision import build_decision
from llm_preflight.pricing import resolve_pricing

STATEMENT = "https://in-toto.io/Statement/v1"
TEST_RESULT = "https://in-toto.io/attestation/test-result/v0.1"
CHECKED = "2026-10-10T08:00:00+00:00"
OBSERVED = "gpt-4.1-mini-2025-04-14"
UNRECORDED = object()
TODAY = date(2026, 10, 17)
CONFIG = {
    "name": "demo",
    "prompt": "Return a JSON object.",
    "validation": {"json_object": True},
    "models": [{"provider": "openai", "model": "gpt-4.1-mini"}],
}
# The repository every gate in this module expects, unless a test says otherwise.
REPO = ("--repository", "acme/app")
GITHUB = {
    "GITHUB_REPOSITORY": "acme/app",
    "GITHUB_WORKFLOW": "preflight",
    "GITHUB_RUN_ID": "4425592351",
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_SHA": "d20ace7968ba43c0219f62d71334c1095bab1602",
    "GITHUB_SERVER_URL": "https://github.com",
}
# The identity a run under GITHUB writes into its result.
RUN_IDENTITY = {
    "repository": "acme/app",
    "workflow": "preflight",
    "runId": "4425592351",
    "runAttempt": "1",
    "commit": "d20ace7968ba43c0219f62d71334c1095bab1602",
    "serverUrl": "https://github.com",
}


@pytest.fixture(autouse=True)
def local_clock_and_environment(monkeypatch):
    """No GitHub identity unless a test sets one, and a pinned verifier clock.

    The run stamp uses that same day. A later wall clock must not make attest
    reject a run this suite just produced.
    """
    for name in GITHUB:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: TODAY)
    wall_now = datetime.now

    class Pinned(datetime):
        @classmethod
        def now(cls, tz=None):
            wall = wall_now(timezone.utc)
            pinned = wall.replace(year=TODAY.year, month=TODAY.month, day=TODAY.day)
            if tz is None:
                return pinned.replace(tzinfo=None)
            return pinned.astimezone(tz)

    monkeypatch.setattr(clock, "datetime", Pinned)


def _run(monkeypatch, capsys, *arguments):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *map(str, arguments)])
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    else:
        code = 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _config(tmp_path, config=CONFIG):
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config))
    return path


def _result(
    tmp_path,
    config_path,
    *,
    state="pass",
    timestamp=CHECKED,
    name="run.json",
    observed=OBSERVED,
    selection=None,
    ci=None,
    route=("openai", "gpt-4.1-mini"),
):
    """A billable single-model result whose decision comes from decision.py.

    `observed=UNRECORDED` or `selection=UNRECORDED` writes a result from before
    that field existed; a default run's selection is the default. `ci` is the
    run-time GitHub Actions identity the run recorded, None outside CI.
    """
    config = load_config(config_path)
    routes = resolve_pricing(resolve_models(config))["models"]
    model = {
        "name": route[1],
        "provider": route[0],
        "model": route[1],
        "samples": [{"valid_output": True}, {"valid_output": True}],
        "summary": {
            "requests": 2,
            "successful": 2,
            "failed": 0,
            "valid_output_rate": 1.0,
        },
        "warmup_summary": {"requests": 1, "successful": 1, "failed": 0},
    }
    if observed is not UNRECORDED:
        model["observed_model"] = observed
    result = {
        "schema_version": 1,
        "run_id": "6f1c2d4e-0000-4000-8000-000000000001",
        "timestamp": timestamp,
        "benchmark": "demo",
        "models": [model],
        "pricing_ledger": [
            {"provider": route[0], "model": route[1], "as_of": "2026-10-16"}
        ],
        "pricing_coverage": {"summary": {"billable": 1}, "models": []},
        "cost_confidence": "complete",
        "total_estimated_cost_usd": 0.0012,
        "cost_coverage": {
            "known_requests": 3,
            "missing_usage_requests": 0,
            "missing_price_requests": 0,
            "unobserved_retry_requests": 0,
        },
        "provenance": provenance(config, routes, "f" * 64),
        "source_config_path": str(config_path.resolve()),
        "ci": ci,
    }
    if selection is not UNRECORDED:
        recorded = selection or {
            "prompt": None,
            "tests": None,
            "environment": None,
            "migration_check": False,
            "smoke": False,
            "repetitions": 5,
        }
        result["selection"] = recorded
        # The same digest run_benchmark stores before redaction.
        result["selection_sha256"] = selection_fingerprint(
            {
                "prompt": recorded["prompt"],
                "tests": recorded["tests"],
                "environment": recorded["environment"],
                "migrationCheck": recorded["migration_check"],
                "smoke": recorded["smoke"],
                "repetitions": recorded["repetitions"],
            }
        )
    if state == "fail":
        model["summary"]["valid_output_rate"] = 0.5
        model["samples"][1]["valid_output"] = False
    if state == "inconclusive":
        result["cost_confidence"] = "partial"
        result["total_estimated_cost_usd"] = None
    result["decision"] = build_decision(result)
    assert result["decision"]["state"] == state
    directory = tmp_path / "results"
    directory.mkdir(exist_ok=True)
    path = directory / name
    path.write_text(json.dumps(result, indent=2))
    return path


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _descriptor(record, name):
    return next(
        item
        for item in record["predicate"]["configuration"]
        if item["name"] == f"llm-preflight/{name}"
    )


# attest


@pytest.mark.parametrize(
    ("state", "verdict", "tests"),
    [
        ("pass", "PASSED", "passedTests"),
        ("inconclusive", "WARNED", "warnedTests"),
        ("fail", "FAILED", "failedTests"),
    ],
)
def test_attest_maps_the_saved_decision_onto_the_test_result_predicate(
    monkeypatch, capsys, tmp_path, state, verdict, tests
):
    monkeypatch.chdir(tmp_path)
    config = _config(tmp_path)
    result = _result(tmp_path, config, state=state)
    saved = json.loads(result.read_text())

    code, out, _ = _run(monkeypatch, capsys, "attest", "results/run.json")

    assert code == 0
    output = tmp_path / "results/run.preflight.json"
    assert "Saved preflight record to results/run.preflight.json" in out
    record = json.loads(output.read_text())
    assert record["_type"] == STATEMENT
    assert record["predicateType"] == TEST_RESULT
    assert record["subject"] == [
        {
            "name": "benchmark.json",
            "digest": {"sha256": _sha256(config)},
            "annotations": {"role": "config"},
        },
        {
            "name": "results/run.json",
            "digest": {"sha256": _sha256(result)},
            "annotations": {"role": "result"},
        },
    ]
    predicate = record["predicate"]
    assert predicate["result"] == verdict
    case = "openai:gpt-4.1-mini/config-prompt"
    for field in ("passedTests", "warnedTests", "failedTests"):
        assert predicate[field] == ([case] if field == tests else [])
    assert [item["name"] for item in predicate["configuration"]] == [
        "llm-preflight/contract",
        "llm-preflight/routes",
        "llm-preflight/pricing",
        "llm-preflight/evidence",
    ]
    for name in ("contract", "routes", "pricing"):
        assert _descriptor(record, name)["digest"] == {
            "sha256": saved["provenance"][f"{name}_sha256"]
        }
    assert _descriptor(record, "routes")["annotations"]["routes"] == [
        {
            "provider": "openai",
            "model": "gpt-4.1-mini",
            "pricingAsOf": "2026-10-16",
            "observedModel": OBSERVED,
            "priceSource": None,
        }
    ]
    evidence = _descriptor(record, "evidence")["annotations"]
    # Verbatim, except the safe next command that names a local path.
    assert "safe_next_command" in saved["decision"]
    assert evidence["decision"] == {
        key: value
        for key, value in saved["decision"].items()
        if key != "safe_next_command"
    }
    sealed = evidence["provenance"]
    assert _descriptor(record, "evidence")["digest"] == {
        "sha256": sealed["evidence_sha256"]
    }
    for key, value in saved["provenance"].items():
        if key != "evidence_sha256":
            assert sealed[key] == value
    # The record seals the selection hash and the verdict. The result file
    # keeps the run's provenance, so its evidence digest differs.
    assert sealed["selection_sha256"] == saved.get("selection_sha256")
    assert sealed["decision_state"] == saved["decision"]["state"]
    assert sealed["blocking_warnings"] == saved["decision"]["blocking_warnings"]
    assert sealed["cost_confidence"] == saved["cost_confidence"]
    assert sealed["evidence_sha256"] == value_fingerprint(
        {key: value for key, value in sealed.items() if key != "evidence_sha256"}
    )
    assert sealed["evidence_sha256"] != saved["provenance"]["evidence_sha256"]
    assert evidence["checkedAt"] == CHECKED
    assert evidence["runId"] == saved["run_id"]
    assert evidence["requests"] == 3
    assert evidence["costConfidence"] == saved["cost_confidence"]
    assert evidence["costUsd"] == saved["total_estimated_cost_usd"]
    assert evidence["retirementSnapshot"] == "2026-12-29"
    assert evidence["claimsNotMade"] == [
        "production behaviour",
        "accuracy beyond the declared validators",
        "safety",
        "other accounts or regions",
    ]
    assert evidence["origin"] == "local"
    assert evidence["ci"] is None
    assert "url" not in predicate


def test_attest_names_no_price_source_for_a_limited_last_tier_without_own_price(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    tier = {
        "up_to_input_tokens": 1000,
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
    }
    model = {
        "provider": "openai_compatible",
        "model": "local",
        "base_url": "https://api.example.com/v1",
        "pricing_tiers": [tier],
    }
    config = _config(tmp_path, {**CONFIG, "models": [model]})
    result = _result(tmp_path, config, route=("openai_compatible", "local"))
    saved = json.loads(result.read_text())
    resolved = resolve_pricing(resolve_models(load_config(config)))
    saved["pricing_ledger"] = resolved["ledger"]
    result.write_text(json.dumps(saved))

    assert _run(monkeypatch, capsys, "attest", "results/run.json")[0] == 0

    record = json.loads((tmp_path / "results/run.preflight.json").read_text())
    routes = _descriptor(record, "routes")["annotations"]["routes"]
    assert routes[0]["priceSource"] is None


@pytest.mark.parametrize(
    ("observed", "recorded", "shown"),
    [
        (UNRECORDED, None, "did not report the model that answered"),
        (None, None, "did not report the model that answered"),
        (
            ["gpt-4.1-mini-a", "gpt-4.1-mini-b"],
            ["gpt-4.1-mini-a", "gpt-4.1-mini-b"],
            "answered as gpt-4.1-mini-a, gpt-4.1-mini-b (responses disagreed)",
        ),
    ],
    ids=["result-before-the-field", "not-reported", "disagreeing"],
)
def test_attest_and_verify_carry_the_observed_model_and_never_guess_one(
    monkeypatch, capsys, tmp_path, observed, recorded, shown
):
    monkeypatch.chdir(tmp_path)
    _result(tmp_path, _config(tmp_path), observed=observed)

    assert _run(monkeypatch, capsys, "attest", "results/run.json")[0] == 0
    record = tmp_path / "results/run.preflight.json"
    routes = _descriptor(json.loads(record.read_text()), "routes")["annotations"]
    _, out, _ = _run(monkeypatch, capsys, "verify", record)
    _, report, _ = _run(monkeypatch, capsys, "verify", record, "--json")

    assert routes["routes"][0]["observedModel"] == recorded
    assert f"Route:     openai:gpt-4.1-mini {shown}\n" in out
    assert json.loads(report)["routes"] == [
        {
            "provider": "openai",
            "model": "gpt-4.1-mini",
            "observed_model": recorded,
            "price_source": None,
        }
    ]


def test_attest_refuses_a_result_without_schema_version_1_provenance(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    result = _result(tmp_path, _config(tmp_path))
    payload = json.loads(result.read_text())
    del payload["provenance"]
    result.write_text(json.dumps(payload))

    code, _, err = _run(monkeypatch, capsys, "attest", result)

    assert code == 2
    assert "schema-version-1 provenance" in err
    assert not (tmp_path / "results/run.preflight.json").exists()


def test_attest_refuses_provenance_that_does_not_match_its_evidence_hash(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    result = _result(tmp_path, _config(tmp_path))
    payload = json.loads(result.read_text())
    payload["provenance"]["contract_sha256"] = "0" * 64
    result.write_text(json.dumps(payload))

    code, _, err = _run(monkeypatch, capsys, "attest", result)

    assert code == 2
    assert "evidence_sha256" in err
    assert not (tmp_path / "results/run.preflight.json").exists()


def test_attest_never_upgrades_an_edited_pass_with_incomplete_cost_evidence(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    result = _result(tmp_path, _config(tmp_path), state="inconclusive")
    payload = json.loads(result.read_text())
    payload["decision"] = {**payload["decision"], "state": "pass"}
    payload["decision"]["blocking_warnings"] = []
    result.write_text(json.dumps(payload))

    code, _, err = _run(monkeypatch, capsys, "attest", result)

    assert code == 2
    assert "cost confidence" in err
    assert not (tmp_path / "results/run.preflight.json").exists()


def test_attest_records_github_actions_identity_and_run_url(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    _result(tmp_path, _config(tmp_path), ci=RUN_IDENTITY)
    for name, value in GITHUB.items():
        monkeypatch.setenv(name, value)

    code, _, _ = _run(monkeypatch, capsys, "attest", "results/run.json")

    assert code == 0
    record = json.loads((tmp_path / "results/run.preflight.json").read_text())
    assert record["predicate"]["url"] == (
        "https://github.com/acme/app/actions/runs/4425592351/attempts/1"
    )
    evidence = _descriptor(record, "evidence")["annotations"]
    assert evidence["origin"] == "github-actions"
    assert evidence["ci"] == {
        "repository": "acme/app",
        "workflow": "preflight",
        "runId": "4425592351",
        "runAttempt": "1",
        "commit": "d20ace7968ba43c0219f62d71334c1095bab1602",
        "serverUrl": "https://github.com",
    }


def test_attest_refuses_an_incomplete_github_actions_identity(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    _result(tmp_path, _config(tmp_path))
    monkeypatch.setenv("GITHUB_RUN_ID", "4425592351")

    code, _, err = _run(monkeypatch, capsys, "attest", "results/run.json")

    assert code == 2
    assert "GITHUB_REPOSITORY" in err
    assert not (tmp_path / "results/run.preflight.json").exists()


@pytest.mark.parametrize("output", ["results/run.json", "results/../results/run.json"])
def test_attest_force_never_replaces_the_result_with_its_record(
    monkeypatch, capsys, tmp_path, output
):
    monkeypatch.chdir(tmp_path)
    _result(tmp_path, _config(tmp_path))
    before = (tmp_path / "results/run.json").read_bytes()

    code, _, err = _run(
        monkeypatch, capsys, "attest", "results/run.json", "--output", output, "--force"
    )

    assert code == 2
    assert "is the result itself" in err
    assert (tmp_path / "results/run.json").read_bytes() == before


@pytest.mark.parametrize("output", ["benchmark.json", "results/../benchmark.json"])
@pytest.mark.parametrize("named", ["recorded", "given", "recorded_beside_given"])
def test_attest_force_never_replaces_the_config_with_its_record(
    monkeypatch, capsys, tmp_path, output, named
):
    monkeypatch.chdir(tmp_path)
    config = _config(tmp_path)
    _result(tmp_path, config)
    flags = []
    if named == "given":
        path = tmp_path / "results/run.json"
        saved = json.loads(path.read_text())
        del saved["source_config_path"]
        path.write_text(json.dumps(saved))
        flags = ["--config", "benchmark.json"]
    elif named == "recorded_beside_given":
        (tmp_path / "copy.json").write_bytes(config.read_bytes())
        flags = ["--config", "copy.json"]
    before = config.read_bytes()

    code, _, err = _run(
        monkeypatch,
        capsys,
        "attest",
        "results/run.json",
        *flags,
        "--output",
        output,
        "--force",
    )

    assert code == 2
    assert "is the benchmark config; refusing to replace it" in err
    assert config.read_bytes() == before


def _record_config_path(tmp_path, source):
    path = tmp_path / "results/run.json"
    saved = json.loads(path.read_text())
    saved["source_config_path"] = source
    path.write_text(json.dumps(saved))


def _existing_record(path):
    """What `--force` may replace: a file marked as a preflight record."""
    record = {
        "_type": STATEMENT,
        "predicateType": TEST_RESULT,
        "predicate": {"configuration": [{"name": "llm-preflight/evidence"}]},
    }
    path.write_text(json.dumps(record))


def _run_piped(monkeypatch, capsys, tmp_path, *flags):
    """`attest` of results/run.json through a pipe, which can be read only once."""
    reader, writer = os.pipe()
    os.write(writer, (tmp_path / "results/run.json").read_bytes())
    os.close(writer)
    try:
        return _run(monkeypatch, capsys, "attest", f"/dev/fd/{reader}", *flags)
    finally:
        os.close(reader)


def test_attest_reads_a_piped_result_once(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    _result(tmp_path, _config(tmp_path))

    new = _run_piped(monkeypatch, capsys, tmp_path, "--output", "proof.json")
    again = _run_piped(
        monkeypatch, capsys, tmp_path, "--output", "proof.json", "--force"
    )

    assert (new[0], again[0]) == (0, 0), (new[2], again[2])
    assert json.loads((tmp_path / "proof.json").read_text())["_type"] == STATEMENT


@pytest.mark.parametrize("flags", [(), ("--config", "copy.json")])
def test_attest_force_of_a_piped_result_never_replaces_the_config(
    monkeypatch, capsys, tmp_path, flags
):
    monkeypatch.chdir(tmp_path)
    config = _config(tmp_path)
    _result(tmp_path, config)
    (tmp_path / "copy.json").write_bytes(config.read_bytes() + b"\n")
    before = config.read_bytes()

    code, _, err = _run_piped(
        monkeypatch,
        capsys,
        tmp_path,
        *flags,
        "--output",
        "benchmark.json",
        "--force",
    )

    assert code == 2
    assert "is the benchmark config; refusing to replace it" in err
    assert config.read_bytes() == before


def test_attest_force_of_a_piped_result_keeps_a_copy_of_the_config(
    monkeypatch, capsys, tmp_path
):
    """A copy is not the config, and not a preflight record either."""
    monkeypatch.chdir(tmp_path)
    config = _config(tmp_path)
    _result(tmp_path, config)
    (tmp_path / "copy.json").write_bytes(config.read_bytes())

    code, _, err = _run_piped(
        monkeypatch, capsys, tmp_path, "--output", "copy.json", "--force"
    )

    assert code == 2
    assert "copy.json is not a preflight record; refusing to replace it" in err
    assert (tmp_path / "copy.json").read_bytes() == config.read_bytes()


def test_attest_force_reads_the_result_only_once(monkeypatch, capsys, tmp_path):
    """Reopening `/dev/stdin` can give nothing back, as it keeps the position."""
    monkeypatch.chdir(tmp_path)
    _result(tmp_path, _config(tmp_path))
    _existing_record(tmp_path / "proof.json")
    reads = []

    def once(read, empty):
        def reader(path, *args, **kwargs):
            if path.name != "run.json":
                return read(path, *args, **kwargs)
            reads.append(path)
            return read(path, *args, **kwargs) if len(reads) == 1 else empty

        return reader

    monkeypatch.setattr(Path, "read_bytes", once(Path.read_bytes, b""))
    monkeypatch.setattr(Path, "read_text", once(Path.read_text, ""))

    code, _, err = _run(
        monkeypatch,
        capsys,
        "attest",
        "results/run.json",
        "--output",
        "proof.json",
        "--force",
    )

    assert code == 0, err


@pytest.mark.parametrize(
    ("recorded", "checked"),
    [("locked/benchmark.json", True), (r"\\host\share\b.json", False)],
)
def test_attest_force_with_config_replaces_a_record_without_the_recorded_path(
    monkeypatch, capsys, tmp_path, recorded, checked
):
    """A folder this user cannot open, or another host, does not stop `--force`."""
    monkeypatch.chdir(tmp_path)
    _result(tmp_path, _config(tmp_path))
    _record_config_path(tmp_path, recorded)
    _existing_record(tmp_path / "proof.json")
    exists = Path.exists
    asked = []

    def unreachable(path):
        asked.append(str(path))
        if str(path) == recorded:
            raise PermissionError(13, "Permission denied", recorded)
        return exists(path)

    monkeypatch.setattr(Path, "exists", unreachable)

    code, _, err = _run(
        monkeypatch,
        capsys,
        "attest",
        "results/run.json",
        "--config",
        "benchmark.json",
        "--output",
        "proof.json",
        "--force",
    )

    assert code == 0, err
    assert json.loads((tmp_path / "proof.json").read_text())["_type"] == STATEMENT
    assert (recorded in asked) is checked


def test_attest_force_checks_a_recorded_network_path_for_a_network_output(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    config = _config(tmp_path)
    _result(tmp_path, config)
    network = r"\\host\share\b.json"
    _record_config_path(tmp_path, network)
    (tmp_path / network).write_bytes(config.read_bytes())

    code, _, err = _run(
        monkeypatch,
        capsys,
        "attest",
        "results/run.json",
        "--config",
        "benchmark.json",
        "--output",
        network,
        "--force",
    )

    assert code == 2
    assert "is the benchmark config" in err


def test_attest_never_overwrites_without_force_and_honours_output(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    _result(tmp_path, _config(tmp_path))
    assert _run(monkeypatch, capsys, "attest", "results/run.json")[0] == 0
    existing = tmp_path / "results/run.preflight.json"
    before = existing.read_text()

    code, _, err = _run(monkeypatch, capsys, "attest", "results/run.json")

    assert code == 2
    assert "already exists; refusing to overwrite it" in err
    assert existing.read_text() == before
    assert _run(monkeypatch, capsys, "attest", "results/run.json", "--force")[0] == 0
    code, out, _ = _run(
        monkeypatch, capsys, "attest", "results/run.json", "--output", "proof.json"
    )
    assert code == 0
    assert "Saved preflight record to proof.json" in out
    assert json.loads((tmp_path / "proof.json").read_text())["_type"] == STATEMENT


def _result_for_record_of(monkeypatch, capsys, tmp_path, size):
    """A saved result whose record is `size` bytes: its prompt name, which the
    record holds once, is padded from the size of an unpadded record."""
    result = _result(tmp_path, _config(tmp_path))
    saved = json.loads(result.read_text())

    def save(prompt_name):
        result.write_text(json.dumps({**saved, "prompt_name": prompt_name}))

    save("p")
    probe = ("attest", "results/run.json", "--output", "probe.json")
    assert _run(monkeypatch, capsys, *probe)[0] == 0
    measured = tmp_path / "probe.json"
    save("p" * (1 + size - measured.stat().st_size))
    measured.unlink()


def test_attest_writes_a_record_of_exactly_the_read_limit(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    limit = attestation.MAX_RECORD_BYTES
    _result_for_record_of(monkeypatch, capsys, tmp_path, limit)

    code, _, err = _run(monkeypatch, capsys, "attest", "results/run.json")

    assert code == 0, err
    record = "results/run.preflight.json"
    assert (tmp_path / record).stat().st_size == limit
    too_large = "the record is larger than"
    verified = _run(monkeypatch, capsys, "verify", record)
    assert too_large not in verified[1] + verified[2]
    report = _gate(monkeypatch, capsys, "benchmark.json", "--records", record)[1]
    assert too_large not in json.dumps(report)
    forced = _run(monkeypatch, capsys, "attest", "results/run.json", "--force")
    assert forced[0] == 0, forced[2]


def test_attest_refuses_a_record_one_byte_over_the_read_limit(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    limit = attestation.MAX_RECORD_BYTES
    _result_for_record_of(monkeypatch, capsys, tmp_path, limit + 1)

    code, out, err = _run(
        monkeypatch,
        capsys,
        "attest",
        "results/run.json",
        "--output",
        "new/proof.json",
        "--json",
    )

    assert code == 2
    assert out == ""
    assert (
        f"new/proof.json would be {limit + 1:,} bytes, over the limit of "
        f"{limit:,} bytes; nothing was written"
    ) in err
    assert not (tmp_path / "new").exists()
    assert sorted(path.name for path in (tmp_path / "results").iterdir()) == [
        "run.json"
    ]


def test_attest_force_leaves_the_existing_record_when_the_new_one_is_too_large(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    _result_for_record_of(
        monkeypatch, capsys, tmp_path, attestation.MAX_RECORD_BYTES + 1
    )
    existing = tmp_path / "results/run.preflight.json"
    _existing_record(existing)
    before = existing.read_bytes()

    code, _, err = _run(monkeypatch, capsys, "attest", "results/run.json", "--force")

    assert code == 2
    assert "nothing was written" in err
    assert existing.read_bytes() == before
    assert sorted(path.name for path in existing.parent.iterdir()) == [
        "run.json",
        "run.preflight.json",
    ]


def test_write_json_counts_the_platform_line_ending(monkeypatch, tmp_path):
    data = {"a": 1}
    unix_size = len((json.dumps(data, indent=2) + "\n").encode())
    monkeypatch.setattr(os, "linesep", "\r\n")

    with pytest.raises(ValueError, match="nothing was written"):
        common.write_json(tmp_path / "record.json", data, max_bytes=unix_size)

    assert not (tmp_path / "record.json").exists()


def test_attest_json_prints_the_path_and_the_record(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    _result(tmp_path, _config(tmp_path))

    code, out, _ = _run(monkeypatch, capsys, "attest", "results/run.json", "--json")

    assert code == 0
    payload = json.loads(out)
    assert payload["path"] == "results/run.preflight.json"
    assert payload["record"] == json.loads(
        (tmp_path / "results/run.preflight.json").read_text()
    )


def test_existing_commands_and_help_are_unchanged(monkeypatch, capsys, tmp_path):
    code, out, _ = _run(monkeypatch, capsys, "--help")
    assert code == 0
    assert "--audit-source" in out
    code, out, _ = _run(monkeypatch, capsys, "report", "--help")
    assert code == 0
    assert "--format" in out
    code, out, _ = _run(monkeypatch, capsys, "--version")
    assert code == 0
    assert out.startswith("llm-preflight ")
    monkeypatch.chdir(tmp_path)
    config = _config(
        tmp_path,
        {"prompt": "ok", "models": [{"provider": "mock", "model": "local"}]},
    )
    code, out, _ = _run(monkeypatch, capsys, config, "--dry-run", "--json")
    assert code == 0
    assert json.loads(out)["requests"] > 0


def _attest(
    monkeypatch,
    capsys,
    tmp_path,
    *,
    state="pass",
    ci=True,
    timestamp=CHECKED,
    name="run.json",
    selection=None,
    route=("openai", "gpt-4.1-mini"),
    observed=OBSERVED,
):
    """Attest one result in tmp_path, the working directory, and return the record path.

    With `ci`, the result was run and is attested in the same GitHub Actions run.
    """
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "benchmark.json"
    if not config.exists():
        _config(tmp_path)
    _result(
        tmp_path,
        config,
        state=state,
        timestamp=timestamp,
        name=name,
        selection=selection,
        ci=RUN_IDENTITY if ci else None,
        route=route,
        observed=observed,
    )
    with monkeypatch.context() as scoped:
        if ci:
            for variable, value in GITHUB.items():
                scoped.setenv(variable, value)
        code, _, err = _run(monkeypatch, capsys, "attest", f"results/{name}")
    assert code == 0, err
    return tmp_path / "results" / name.replace(".json", ".preflight.json")


def _edit_record(path, edit):
    record = json.loads(path.read_text())
    edit(record)
    path.write_text(json.dumps(record))


EDGE_TIMESTAMPS = ["9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00"]


def _set_checked_at(value):
    return lambda record: _evidence(record).update(checkedAt=value)


# verify


def test_verify_reports_intact_and_fresh_with_snapshot_and_signature_note(
    monkeypatch, capsys, tmp_path
):
    record = _attest(monkeypatch, capsys, tmp_path)

    code, out, _ = _run(monkeypatch, capsys, "verify", record)

    assert code == 0
    assert "Integrity: intact" in out
    assert (
        "Freshness: fresh — checked 2026-10-10, 7 days ago; "
        "fresh until 2026-11-09 (limit 30 days)"
    ) in out
    assert "Subject:   result results/run.json: matches" in out
    assert f"Route:     openai:gpt-4.1-mini answered as {OBSERVED}\n" in out
    assert (
        "Origin:    GitHub Actions "
        "https://github.com/acme/app/actions/runs/4425592351/attempts/1"
    ) in out
    assert "Snapshot:  retirement snapshot 2026-12-29 (this verifier)" in out
    assert "Signature: not checked here — use gh attestation verify" in out
    assert out.rstrip().endswith("Exit 0.")
    code, out, _ = _run(monkeypatch, capsys, "verify", record, "--json")
    report = json.loads(out)
    assert code == 0
    assert report["integrity"]["ok"] is True
    assert report["freshness"]["state"] == "fresh"
    assert report["freshness"]["age_days"] == 7
    assert report["retirement_snapshot"] == "2026-12-29"
    assert report["signature"] == "not checked here — use gh attestation verify"
    assert report["origin"] == "github-actions"


def test_verify_flags_a_tampered_result_file_but_keeps_freshness_separate(
    monkeypatch, capsys, tmp_path
):
    record = _attest(monkeypatch, capsys, tmp_path)
    result = tmp_path / "results/run.json"
    result.write_text(result.read_text().replace('"complete"', '"partial"'))

    code, out, _ = _run(monkeypatch, capsys, "verify", record, "--json")

    report = json.loads(out)
    assert code == 1
    assert report["integrity"]["ok"] is False
    assert report["integrity"]["problems"] == [
        "the result file results/run.json does not match its subject digest"
    ]
    assert report["freshness"]["state"] == "fresh"


def test_verify_reports_a_changed_config_without_failing_integrity(
    monkeypatch, capsys, tmp_path
):
    record = _attest(monkeypatch, capsys, tmp_path)
    (tmp_path / "benchmark.json").write_text(json.dumps({**CONFIG, "name": "renamed"}))

    code, out, _ = _run(monkeypatch, capsys, "verify", record)

    assert code == 0
    assert "Subject:   config benchmark.json: changed since the check" in out
    assert "Integrity: intact" in out


def _evidence(record):
    return _descriptor(record, "evidence")["annotations"]


@pytest.mark.parametrize(
    ("edit", "problem"),
    [
        (
            lambda record: _evidence(record).update(costConfidence="partial"),
            "a PASSED record needs complete cost confidence",
        ),
        (
            lambda record: _evidence(record)["decision"].update(
                blocking_warnings=["Cost confidence is partial."]
            ),
            "a PASSED record cannot carry blocking warnings",
        ),
        (
            lambda record: record.update(
                predicateType="https://slsa.dev/provenance/v1"
            ),
            "predicateType is not the in-toto test-result v0.1 predicate",
        ),
        (
            lambda record: _evidence(record)["decision"].update(state="inconclusive"),
            "PASSED does not match the inconclusive decision",
        ),
        (
            lambda record: _descriptor(record, "contract")["digest"].update(
                sha256="0" * 64
            ),
            "llm-preflight/contract digest does not match provenance.contract_sha256",
        ),
        (
            lambda record: record["predicate"].update(
                url="https://github.com/acme/other/actions/runs/1/attempts/1"
            ),
            "predicate.url does not match the GitHub Actions identity",
        ),
        *(
            (
                lambda record, value=value: _descriptor(record, "routes")[
                    "annotations"
                ]["routes"][0].update(observedModel=value),
                "llm-preflight/routes carries a malformed observedModel",
            )
            for value in (7, "", "gpt\x1b[31m", ["gpt-a"], ["gpt-a", "gpt-a"])
        ),
    ],
)
def test_verify_rejects_an_internally_inconsistent_record(
    monkeypatch, capsys, tmp_path, edit, problem
):
    record = _attest(monkeypatch, capsys, tmp_path)
    _edit_record(record, edit)

    code, out, _ = _run(monkeypatch, capsys, "verify", record, "--json")

    assert code == 1
    assert problem in json.loads(out)["integrity"]["problems"]


@pytest.mark.parametrize("checked_at", EDGE_TIMESTAMPS)
def test_verify_reports_an_unconvertible_checked_at_as_an_integrity_problem(
    monkeypatch, capsys, tmp_path, checked_at
):
    record = _attest(monkeypatch, capsys, tmp_path)
    _edit_record(record, lambda data: _evidence(data).update(checkedAt=checked_at))

    code, out, err = _run(monkeypatch, capsys, "verify", record, "--json")

    report = json.loads(out)
    assert code == 1
    assert any(
        "checkedAt is not a timezone-qualified ISO-8601 timestamp" in problem
        for problem in report["integrity"]["problems"]
    )
    assert report["freshness"]["state"] == "unknown"
    assert "Traceback" not in err


@pytest.mark.parametrize(
    ("today", "state", "exit_code"),
    [(date(2026, 11, 9), "fresh", 0), (date(2026, 11, 10), "stale", 3)],
)
def test_verify_freshness_boundary_is_inclusive_at_max_age_days(
    monkeypatch, capsys, tmp_path, today, state, exit_code
):
    record = _attest(monkeypatch, capsys, tmp_path)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: today)

    code, out, _ = _run(monkeypatch, capsys, "verify", record, "--json")

    report = json.loads(out)
    assert code == exit_code
    assert report["integrity"]["ok"] is True
    assert report["freshness"]["state"] == state
    assert report["freshness"]["valid_until"] == "2026-11-09"


def test_verify_marks_a_record_superseded_once_its_route_retires(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2027, 1, 15))
    record = _attest(monkeypatch, capsys, tmp_path, timestamp="2027-01-10T08:00:00Z")

    code, out, _ = _run(monkeypatch, capsys, "verify", record)

    assert code == 3
    assert "Integrity: intact" in out
    assert "Freshness: superseded — checked 2027-01-10, 5 days ago" in out
    assert "- openai:gpt-4.1-mini retired on 2027-01-14" in out
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2027, 1, 14))
    assert _run(monkeypatch, capsys, "verify", record)[0] == 3
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2027, 1, 13))
    assert _run(monkeypatch, capsys, "verify", record)[0] == 0


def test_gemini_4_argon_record_is_superseded_from_its_routing_date(
    monkeypatch, capsys, tmp_path
):
    _config(
        tmp_path,
        {**CONFIG, "models": [{"provider": "gemini", "model": "gemini-4-argon"}]},
    )
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 12, 14))
    record = _attest(
        monkeypatch,
        capsys,
        tmp_path,
        route=("gemini", "gemini-4-argon"),
        observed="gemini-4-argon-001",
        timestamp="2026-12-10T08:00:00Z",
    )
    assert _gate(monkeypatch, capsys, "--records", "results")[0] == 0
    assert _run(monkeypatch, capsys, "verify", record)[0] == 0
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 12, 15))

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (1, "superseded")
    assert "gemini:gemini-4-argon (retired on 2026-12-15)" in report["why"]
    assert _run(monkeypatch, capsys, "verify", record)[0] == 3


def _alias_route_record(monkeypatch, capsys, tmp_path):
    """A CI record whose checked route is the alias `anthropic:claude-opus-4-1`."""
    _config(
        tmp_path,
        {**CONFIG, "models": [{"provider": "anthropic", "model": "claude-opus-4-1"}]},
    )
    return _attest(
        monkeypatch,
        capsys,
        tmp_path,
        route=("anthropic", "claude-opus-4-1"),
        observed=UNRECORDED,
        timestamp="2026-11-09T08:00:00Z",
    )


def test_verify_marks_a_record_superseded_when_its_route_is_a_retired_alias(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 11, 10))
    record = _alias_route_record(monkeypatch, capsys, tmp_path)

    code, out, _ = _run(monkeypatch, capsys, "verify", record)

    assert code == 3
    assert "Freshness: superseded" in out
    assert "- anthropic:claude-opus-4-1 retired on 2026-08-05" in out


def test_gate_blocks_a_record_whose_route_is_a_retired_alias(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 11, 10))
    _alias_route_record(monkeypatch, capsys, tmp_path)

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (1, "superseded")
    assert "anthropic:claude-opus-4-1 (retired on 2026-08-05)" in report["why"]


def test_gate_ignores_an_overlay_that_clears_a_retired_route(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 11, 10))
    _alias_route_record(monkeypatch, capsys, tmp_path)
    row = {
        "status": "active",
        "as_of": "2026-11-09",
        "source_url": "https://example.com/models",
    }
    overlay = tmp_path / ".llm-preflight" / "models.json"
    overlay.parent.mkdir(exist_ok=True)
    overlay.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "retirements": {"anthropic": {"claude-opus-4-1": row}},
            }
        )
    )
    monkeypatch.chdir(tmp_path)

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (1, "superseded")


def test_verify_rejects_unreadable_records_and_invalid_max_age(
    monkeypatch, capsys, tmp_path
):
    record = _attest(monkeypatch, capsys, tmp_path)
    code, _, err = _run(monkeypatch, capsys, "verify", record, "--max-age-days", "0")
    assert code == 2
    assert "1 to 3650" in err
    broken = tmp_path / "broken.preflight.json"
    broken.write_text("{not json")
    code, _, err = _run(monkeypatch, capsys, "verify", broken)
    assert code == 2
    assert "error:" in err


# gate


def _gate(monkeypatch, capsys, *arguments, repository=REPO):
    code, out, err = _run(
        monkeypatch, capsys, "gate", *repository, *arguments, "--json"
    )
    assert out, err
    return code, json.loads(out)


def test_gate_passes_on_a_fresh_passing_ci_record(monkeypatch, capsys, tmp_path):
    _attest(monkeypatch, capsys, tmp_path)

    code, out, _ = _run(monkeypatch, capsys, "gate", *REPO, "--records", "results")

    assert code == 0
    assert out == (
        "Gate: pass — a fresh passing preflight matches this contract.\n"
        "Why:  Run 4425592351 on acme/app passed this contract, its prompts and its routes on "
        "2026-10-10 (7 days old); it stays fresh until 2026-11-09. "
        f"openai:gpt-4.1-mini answered as {OBSERVED}. "
        "The signature is not checked here — use gh attestation verify.\n"
        "Exit 0.\n"
    )
    code, report = _gate(monkeypatch, capsys, "benchmark.json", "--records", "results")
    assert code == 0
    assert report["decision"] == "pass"
    assert report["reason_code"] == "fresh_pass"
    assert report["next"] == []
    assert report["network_accessed"] is False
    assert [(item["path"], item["verdict"]) for item in report["records"]] == [
        ("results/run.preflight.json", "pass")
    ]
    assert report["records"][0]["routes"] == [
        {
            "provider": "openai",
            "model": "gpt-4.1-mini",
            "observed_model": OBSERVED,
            "price_source": None,
        }
    ]


@pytest.mark.parametrize(
    ("flag", "environment", "reason_code"),
    [
        (("--repository", "acme/app"), {}, "fresh_pass"),
        (("--repository", "ACME/App"), {}, "fresh_pass"),
        (("--repository", "acme/other"), {}, "foreign_record"),
        (("--repository", "other/app"), {}, "foreign_record"),
        ((), {"GITHUB_REPOSITORY": "acme/app"}, "fresh_pass"),
        (
            (),
            {
                "GITHUB_REPOSITORY": "Acme/APP",
                "GITHUB_SERVER_URL": "https://GitHub.com",
            },
            "fresh_pass",
        ),
        ((), {"GITHUB_REPOSITORY": "fork/app"}, "foreign_record"),
        (
            (),
            {
                "GITHUB_REPOSITORY": "acme/app",
                "GITHUB_SERVER_URL": "https://ghe.example.com",
            },
            "foreign_record",
        ),
        (("--repository", "ACME/App"), {"GITHUB_REPOSITORY": "acme/app"}, "fresh_pass"),
    ],
    ids=[
        "flag",
        "flag-case-insensitive",
        "flag-other-name",
        "flag-other-owner",
        "environment",
        "environment-case-insensitive",
        "environment-fork",
        "environment-other-server",
        "flag-agrees-with-environment",
    ],
)
def test_gate_counts_only_records_from_the_expected_repository(
    monkeypatch, capsys, tmp_path, flag, environment, reason_code
):
    _attest(monkeypatch, capsys, tmp_path)
    for variable, value in environment.items():
        monkeypatch.setenv(variable, value)

    code, report = _gate(monkeypatch, capsys, "--records", "results", repository=flag)

    assert report["reason_code"] == reason_code
    assert code == (0 if reason_code == "fresh_pass" else 1)
    if reason_code == "foreign_record":
        assert report["records"][0]["verdict"] == "foreign_record"
        assert "comes from acme/app on https://github.com, not " in report["why"]
        assert report["next"][0] == "run the bounded check in this repository's CI"


def test_gate_cannot_decide_without_the_expected_repository(
    monkeypatch, capsys, tmp_path
):
    _attest(monkeypatch, capsys, tmp_path)

    code, out, _ = _run(monkeypatch, capsys, "gate", "--records", "results")
    _, report = _gate(monkeypatch, capsys, "--records", "results", repository=())

    assert (code, report["decision"], report["reason_code"]) == (
        3,
        "undecided",
        "repository_unknown",
    )
    assert out.startswith("Gate: cannot decide")
    assert "GITHUB_REPOSITORY" in report["why"]
    assert report["next"] == [
        (
            "llm-preflight gate benchmark.json --repository OWNER/NAME --records "
            "results   (the repository this tree belongs to)"
        )
    ]
    assert report["repository"] is None


@pytest.mark.parametrize("value", ["acme", "acme/app/extra", "acme/app\n", "../app"])
def test_gate_refuses_a_malformed_expected_repository(
    monkeypatch, capsys, tmp_path, value
):
    _attest(monkeypatch, capsys, tmp_path)

    code, _, err = _run(
        monkeypatch, capsys, "gate", "--repository", value, "--records", "results"
    )

    assert code == 2
    assert "OWNER/NAME" in err


def test_verify_shows_the_record_repository(monkeypatch, capsys, tmp_path):
    record = _attest(monkeypatch, capsys, tmp_path)
    local = _attest(monkeypatch, capsys, tmp_path, ci=False, name="local.json")

    _, out, _ = _run(monkeypatch, capsys, "verify", record)
    _, report, _ = _run(monkeypatch, capsys, "verify", record, "--json")
    _, local_out, _ = _run(monkeypatch, capsys, "verify", local)

    assert "Repository: acme/app on https://github.com\n" in out
    assert json.loads(report)["repository"] == "acme/app"
    assert "Repository: none — a local record\n" in local_out


def test_gate_blocks_a_changed_contract_why_first_then_next_steps(
    monkeypatch, capsys, tmp_path
):
    record = _attest(monkeypatch, capsys, tmp_path)
    recorded = _descriptor(json.loads(record.read_text()), "contract")["digest"]
    (tmp_path / "benchmark.json").write_text(
        json.dumps({**CONFIG, "validation": {"json_array": True}})
    )

    code, out, _ = _run(monkeypatch, capsys, "gate", *REPO, "--records", "results")
    _, report = _gate(monkeypatch, capsys, "--records", "results")

    assert code == 1
    assert report["reason_code"] == "contract_changed"
    assert report["why"] == (
        f"benchmark.json changed (contract {recorded['sha256'][:8]}… → "
        f"{report['contract_sha256'][:8]}…). The latest record "
        "(run 4425592351, 7 days old) checked a different contract."
    )
    assert out == (
        "Gate: blocked — no fresh passing preflight for this contract.\n"
        f"Why:  {report['why']}\n"
        "Next: 1. llm-preflight benchmark.json --dry-run   (free: plan and cost)\n"
        "      2. approve the plan, then run the bounded check\n"
        "      3. llm-preflight attest results/<new>.json   (CI does this for you)\n"
        "Exit 1.\n"
    )


def _change_route(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        json.dumps({**CONFIG, "models": [{"provider": "openai", "model": "gpt-4.1"}]})
    )


def _commit(tmp_path, record):
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed")
    for arguments in (
        ["init", "-q"],
        ["add", str(record)],
        ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "r"],
    ):
        subprocess.run([git, *arguments], cwd=tmp_path, check=True)


@pytest.mark.parametrize(
    ("reason_code", "attest", "after"),
    [
        ("no_record", None, lambda tmp_path, record: record.unlink()),
        ("routes_changed", {}, lambda tmp_path, record: _change_route(tmp_path)),
        ("inconclusive_record", {"state": "inconclusive"}, None),
        ("failed_record", {"state": "fail"}, None),
        ("local_record", {"ci": False}, None),
        (
            "inconsistent_record",
            {},
            lambda tmp_path, record: _edit_record(
                record, lambda data: _evidence(data).update(costConfidence="partial")
            ),
        ),
        ("committed_record", {}, _commit),
    ],
)
def test_gate_blocks_with_each_reason_code(
    monkeypatch, capsys, tmp_path, reason_code, attest, after
):
    record = _attest(monkeypatch, capsys, tmp_path, **(attest or {}))
    if after is not None:
        after(tmp_path, record)

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert code == 1
    assert report["decision"] == "blocked"
    assert report["reason_code"] == reason_code
    assert report["why"]
    assert report["next"]


def test_gate_accepts_an_untracked_record_inside_a_git_work_tree(
    monkeypatch, capsys, tmp_path
):
    record = _attest(monkeypatch, capsys, tmp_path)
    _commit(tmp_path, tmp_path / "benchmark.json")

    code, report = _gate(monkeypatch, capsys, "--records", record)

    assert code == 0
    assert report["reason_code"] == "fresh_pass"


@pytest.mark.parametrize(
    ("today", "reason_code", "exit_code"),
    [
        (date(2026, 11, 9), "fresh_pass", 0),
        (date(2026, 11, 10), "stale", 1),
    ],
)
def test_gate_freshness_boundary_under_a_shifted_clock(
    monkeypatch, capsys, tmp_path, today, reason_code, exit_code
):
    _attest(monkeypatch, capsys, tmp_path)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: today)

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (exit_code, reason_code)


@pytest.mark.parametrize("value", ["abc", "1.5", ""])
@pytest.mark.parametrize("argv", [("verify", "record.json"), ("gate",)])
def test_max_age_days_error_names_the_accepted_value(monkeypatch, capsys, argv, value):
    code, _, err = _run(monkeypatch, capsys, *argv, "--max-age-days", value)

    assert code == 2
    assert "must be a whole number of days, 1 to 3650" in err
    assert "max_age_days value" not in err


def test_gate_max_age_days_shortens_freshness(monkeypatch, capsys, tmp_path):
    _attest(monkeypatch, capsys, tmp_path)

    code, report = _gate(
        monkeypatch, capsys, "--records", "results", "--max-age-days", "6"
    )

    assert (code, report["reason_code"]) == (1, "stale")
    assert "older than the 6 days allowed" in report["why"]


def test_gate_blocks_a_record_superseded_by_the_verifier_snapshot(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2027, 1, 13))
    _attest(monkeypatch, capsys, tmp_path, timestamp="2027-01-10T08:00:00Z")
    assert _gate(monkeypatch, capsys, "--records", "results")[0] == 0
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2027, 1, 14))

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (1, "superseded")
    assert "openai:gpt-4.1-mini (retired on 2027-01-14)" in report["why"]
    assert "2026-12-29" in report["why"]


@pytest.mark.parametrize(
    ("older", "newer", "reason_code"),
    [("pass", "fail", "failed_record"), ("fail", "pass", "fresh_pass")],
)
def test_gate_decides_on_the_newest_matching_record(
    monkeypatch, capsys, tmp_path, older, newer, reason_code
):
    _attest(
        monkeypatch,
        capsys,
        tmp_path,
        state=older,
        timestamp="2026-10-05T08:00:00+00:00",
        name="older.json",
    )
    _attest(monkeypatch, capsys, tmp_path, state=newer, name="newer.json")

    _, report = _gate(monkeypatch, capsys, "--records", "results")

    assert report["reason_code"] == reason_code
    assert sorted(item["verdict"] for item in report["records"]) == sorted(
        ["pass", "failed_record"]
    )


def test_gate_ignores_a_newer_record_for_another_contract(
    monkeypatch, capsys, tmp_path
):
    _attest(monkeypatch, capsys, tmp_path, timestamp="2026-10-05T08:00:00+00:00")
    (tmp_path / "benchmark.json").write_text(
        json.dumps({**CONFIG, "validation": {"json_array": True}})
    )
    _attest(monkeypatch, capsys, tmp_path, state="fail", name="other.json")
    (tmp_path / "benchmark.json").write_text(json.dumps(CONFIG))

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (0, "fresh_pass")


def test_gate_prefers_a_failure_over_a_pass_of_the_same_age(
    monkeypatch, capsys, tmp_path
):
    _attest(monkeypatch, capsys, tmp_path, name="a.json")
    _attest(monkeypatch, capsys, tmp_path, state="fail", name="b.json")

    assert _gate(monkeypatch, capsys, "--records", "results")[1]["reason_code"] == (
        "failed_record"
    )


def test_gate_cannot_decide_when_a_record_or_the_config_cannot_be_read(
    monkeypatch, capsys, tmp_path
):
    _attest(monkeypatch, capsys, tmp_path)
    broken = tmp_path / "results/broken.preflight.json"
    broken.write_text("{not json")

    code, out, _ = _run(monkeypatch, capsys, "gate", *REPO, "--records", "results")
    assert code == 3
    assert out.startswith(
        "Gate: cannot decide — an input is missing or could not be read.\n"
    )
    assert out.rstrip().endswith("Exit 3.")
    _, report = _gate(monkeypatch, capsys, "--records", "results")
    assert (report["decision"], report["reason_code"]) == ("undecided", "record_error")
    assert "results/broken.preflight.json cannot be checked" in report["why"]
    broken.unlink()
    code, report = _gate(monkeypatch, capsys, "--records", "missing")
    assert (code, report["reason_code"]) == (3, "record_error")
    code, report = _gate(monkeypatch, capsys, "absent.json", "--records", "results")
    assert (code, report["reason_code"]) == (3, "config_error")
    assert "absent.json" in report["why"]


def test_gate_cannot_fingerprint_discovered_routes_offline(
    monkeypatch, capsys, tmp_path
):
    _attest(monkeypatch, capsys, tmp_path)
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {"prompt": "ok", "discovery": [{"provider": "openrouter", "limit": 1}]}
        )
    )
    monkeypatch.setattr(
        "llm_preflight.catalog.discover_models",
        lambda *_: pytest.fail("network discovery"),
    )

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (3, "config_error")
    assert "discovery" in report["why"]


@pytest.mark.parametrize("field", ["warmups", "repetitions", "suite_repetitions"])
def test_gate_cannot_decide_on_a_negative_run_count(
    monkeypatch, capsys, tmp_path, field
):
    _attest(monkeypatch, capsys, tmp_path)
    _config(tmp_path, {**CONFIG, field: -1})

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (3, "config_error")
    assert f"'{field}' must be a non-negative integer" in report["why"]


def test_gate_text_and_json_carry_the_same_why_and_next(monkeypatch, capsys, tmp_path):
    _attest(monkeypatch, capsys, tmp_path, state="inconclusive")

    _, out, _ = _run(monkeypatch, capsys, "gate", *REPO, "--records", "results")
    _, report = _gate(monkeypatch, capsys, "--records", "results")

    assert report["reason_code"] == "inconclusive_record"
    assert f"Why:  {report['why']}\n" in out
    for number, step in enumerate(report["next"], 1):
        assert f"{number}. {step}\n" in out


def test_gate_opens_no_network_connection(monkeypatch, capsys, tmp_path):
    _attest(monkeypatch, capsys, tmp_path)

    def refuse(*args, **kwargs):
        raise AssertionError("gate opened a network connection")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)

    assert _gate(monkeypatch, capsys, "--records", "results")[0] == 0


def test_gate_fingerprints_match_the_provenance_of_a_real_run(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    _config(
        tmp_path,
        {
            "name": "mock",
            "prompts": [
                {
                    "name": "json",
                    "prompt": "Return JSON.",
                    "validation": {"json_object": True},
                }
            ],
            "profiles": "json",
            "aliases": {
                "local": {"provider": "mock", "model": "local", "response": "{}"}
            },
            "models": ["local"],
            "presets": ["json"],
            "repetitions": 1,
            "warmups": 0,
        },
    )
    for variable, value in GITHUB.items():
        monkeypatch.setenv(variable, value)
    code, _, err = _run(
        monkeypatch, capsys, "benchmark.json", "--output-dir", "results"
    )
    assert code == 3, err
    (result,) = (tmp_path / "results").glob("*-mock-*.json")
    assert _run(monkeypatch, capsys, "attest", result)[0] == 0

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (1, "inconclusive_record")
    record = json.loads(result.with_suffix(".preflight.json").read_text())
    assert record["predicate"]["warnedTests"] == ["mock:local/json"]


SELECTION_CONFIG = {
    "name": "selection",
    "prompt": "Reply with ok.",
    "validation": {"exact": "ok"},
    "prompts": [
        {
            "name": "json",
            "prompt": "Return JSON.",
            "validation": {"json_object": True},
        }
    ],
    "environments": {
        "staging": {
            "models": [{"provider": "mock", "model": "staging", "response": "{}"}]
        }
    },
    "models": [{"provider": "mock", "model": "local", "response": "{}"}],
    "repetitions": 1,
    "warmups": 0,
}


DEFAULT_SELECTION = {
    "prompt": None,
    "tests": None,
    "environment": None,
    "migrationCheck": False,
    "smoke": False,
}


def test_a_run_is_stamped_on_the_verifier_day_not_a_later_wall_clock(
    monkeypatch, capsys, tmp_path
):
    """The suite's verifier is TODAY. A later wall clock must not date the run
    after that day, or attest rejects the run the suite just produced."""
    monkeypatch.chdir(tmp_path)
    _config(tmp_path, SELECTION_CONFIG)
    code, _, err = _run(
        monkeypatch, capsys, "benchmark.json", "--output-dir", "results"
    )
    assert code in {1, 3}, err
    (result,) = (tmp_path / "results").glob("*-selection*.json")
    stamped = json.loads(result.read_text())["timestamp"]
    assert stamped[:10] == TODAY.isoformat(), stamped
    assert _run(monkeypatch, capsys, "attest", result)[0] == 0


def _selected_run(monkeypatch, capsys, tmp_path, *flags):
    """Run SELECTION_CONFIG, or the benchmark.json already there, on the mock
    provider under flags, and attest it in the same GitHub Actions run."""
    monkeypatch.chdir(tmp_path)
    if not (tmp_path / "benchmark.json").exists():
        _config(tmp_path, SELECTION_CONFIG)
    with monkeypatch.context() as scoped:
        for variable, value in GITHUB.items():
            scoped.setenv(variable, value)
        code, _, err = _run(
            monkeypatch, capsys, "benchmark.json", *flags, "--output-dir", "results"
        )
        assert code in {1, 3}, err
        (result,) = (tmp_path / "results").glob("*-selection*.json")
        assert _run(monkeypatch, capsys, "attest", result)[0] == 0
    # The verifier's clock is the run's own date, so freshness never depends on
    # when the suite runs.
    ran = date.fromisoformat(json.loads(result.read_text())["timestamp"][:10])
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: ran)
    return result.with_suffix(".preflight.json")


@pytest.mark.parametrize(
    ("flags", "gate_flags", "selection"),
    [
        ((), (), {}),
        (("--prompt", "json"), ("--prompt", "json"), {"prompt": "json"}),
        (("--tests", "json"), ("--tests", "json"), {"tests": "json"}),
        (
            ("--tests", "classification,json"),
            ("--tests", "json,exact-routing-check"),
            {"tests": "exact-routing-check,json"},
        ),
        (("--migration-check",), ("--migration-check",), {"migrationCheck": True}),
        (("--env", "staging"), ("--env", "staging"), {"environment": "staging"}),
        (
            ("--env", "staging", "--prompt", "json"),
            ("--prompt", "json", "--env", "staging"),
            {"prompt": "json", "environment": "staging"},
        ),
        (("--env-file", "ci.env"), (), {}),
        (("--smoke",), ("--smoke",), {"smoke": True}),
        (
            ("--smoke", "--tests", "json"),
            ("--tests", "json", "--smoke"),
            {"smoke": True, "tests": "json"},
        ),
        (("--tests", "json"), ("--tests", "json,"), {"tests": "json"}),
    ],
    ids=[
        "default",
        "prompt",
        "tests",
        "tests-in-another-order",
        "migration-check",
        "environment",
        "environment-and-prompt",
        "env-file",
        "smoke",
        "smoke-and-tests",
        "tests-with-a-trailing-comma",
    ],
)
def test_gate_matches_a_real_run_under_the_same_selection(
    monkeypatch, capsys, tmp_path, flags, gate_flags, selection
):
    (tmp_path / "ci.env").write_text("PARITY_FIXTURE=sk-synthetic-secret\n")
    monkeypatch.setenv("PARITY_FIXTURE", "already-set")
    record = _selected_run(monkeypatch, capsys, tmp_path, *flags)

    code, report = _gate(monkeypatch, capsys, *gate_flags, "--records", "results")

    entry = report["records"][0]
    assert code == 1
    assert entry["verdict"] in {"failed_record", "inconclusive_record"}, entry
    # SELECTION_CONFIG runs one repetition per prompt, as does every test suite.
    expected = {**DEFAULT_SELECTION, **selection, "repetitions": 1}
    recorded = _descriptor(json.loads(record.read_text()), "evidence")["annotations"]
    assert recorded["selection"] == expected
    assert entry["selection"] == expected
    assert report["selection"] == expected
    # The env file only supplies credentials: neither its path nor a value is kept.
    assert "sk-synthetic-secret" not in record.read_text()
    assert "ci.env" not in record.read_text()


@pytest.mark.parametrize(
    ("flags", "gate_flags", "ran", "requires"),
    [
        (("--tests", "json"), (), "--tests json", "a default run"),
        (("--prompt", "json"), (), "--prompt json", "a default run"),
        ((), ("--env", "staging"), "a default run", "--env staging"),
        (
            ("--migration-check",),
            ("--tests", "json"),
            "--migration-check",
            "--tests json",
        ),
    ],
)
def test_gate_blocks_a_record_made_under_another_selection(
    monkeypatch, capsys, tmp_path, flags, gate_flags, ran, requires
):
    _selected_run(monkeypatch, capsys, tmp_path, *flags)

    code, report = _gate(monkeypatch, capsys, *gate_flags, "--records", "results")

    assert (code, report["reason_code"]) == (1, "selection_changed")
    assert f"ran {ran}" in report["why"]
    assert f"this gate requires {requires}" in report["why"]
    assert report["next"][0].startswith(
        " ".join(["llm-preflight benchmark.json", *gate_flags, "--dry-run"])
    )
    assert report["next"][-1] == (
        f"if CI runs {ran} on purpose, give the gate the same selection"
    )


def test_gate_blocks_a_record_that_does_not_record_its_selection(
    monkeypatch, capsys, tmp_path
):
    record = _attest(monkeypatch, capsys, tmp_path, selection=UNRECORDED)

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (
        json.loads(record.read_text())["predicate"]["configuration"][3]["annotations"][
            "selection"
        ]
        is None
    )
    assert (code, report["reason_code"]) == (1, "selection_changed")
    assert "does not record which selection it ran" in report["why"]


def test_gate_explains_a_record_without_the_hash_of_its_raw_selection(
    monkeypatch, capsys, tmp_path
):
    """A record with the same flags but no selection hash ran no other
    selection: the why names the missing hash and the version that records it."""
    monkeypatch.chdir(tmp_path)
    config = _config(tmp_path)
    result = _result(tmp_path, config, ci=RUN_IDENTITY)
    data = json.loads(result.read_text())
    del data["selection_sha256"]
    result.write_text(json.dumps(data, indent=2))
    with monkeypatch.context() as scoped:
        for variable, value in GITHUB.items():
            scoped.setenv(variable, value)
        code, _, err = _run(monkeypatch, capsys, "attest", "results/run.json")
    assert code == 0, err

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (1, "selection_changed")
    assert report["records"][0]["reason"] == "does not record its raw selection"
    assert "does not carry the hash of its raw selection" in report["why"]
    assert "attest with llm-preflight 2.22.0 or later" in report["why"]
    assert "not the selection this gate requires" not in report["why"]


def test_gate_under_a_selection_detects_a_change_to_the_selected_prompt(
    monkeypatch, capsys, tmp_path
):
    _selected_run(monkeypatch, capsys, tmp_path, "--prompt", "json")
    edited = copy.deepcopy(SELECTION_CONFIG)
    edited["prompts"][0]["validation"] = {"json_array": True}
    _config(tmp_path, edited)

    code, report = _gate(
        monkeypatch, capsys, "--prompt", "json", "--records", "results"
    )

    assert (code, report["reason_code"]) == (1, "contract_changed")
    assert report["next"][0].startswith(
        "llm-preflight benchmark.json --prompt json --dry-run"
    )
    _config(tmp_path, {**SELECTION_CONFIG, "prompts": []})

    code, report = _gate(
        monkeypatch, capsys, "--prompt", "json", "--records", "results"
    )

    assert (code, report["reason_code"]) == (3, "config_error")
    assert "unknown custom prompt 'json'" in report["why"]


@pytest.mark.parametrize(
    "flags",
    [
        ("--prompt", "json", "--tests", "json"),
        ("--migration-check", "--prompt", "json"),
        ("--migration-check", "--tests", "json"),
    ],
)
def test_gate_refuses_the_selections_a_run_refuses(
    monkeypatch, capsys, tmp_path, flags
):
    _config(tmp_path, SELECTION_CONFIG)
    monkeypatch.chdir(tmp_path)

    code, _, err = _run(
        monkeypatch, capsys, "gate", *REPO, *flags, "--records", "results"
    )

    assert code == 2
    assert "cannot be combined" in err


@pytest.mark.parametrize("output", [(), ("--json",)], ids=["text", "json"])
@pytest.mark.parametrize("tests", ["", " ", ",", " , "])
def test_gate_refuses_a_tests_value_that_names_no_test(
    monkeypatch, capsys, tmp_path, tests, output
):
    # A passing default-run record is present, so an ignored value would exit 0.
    _attest(monkeypatch, capsys, tmp_path)

    code, out, err = _run(
        monkeypatch,
        capsys,
        "gate",
        *REPO,
        "--tests",
        tests,
        "--records",
        "results",
        *output,
    )

    assert (code, out) == (2, "")
    assert "--tests needs at least one test name" in err


@pytest.mark.parametrize("flags", [("--prompt", "json"), ("--migration-check",)])
def test_gate_names_the_empty_tests_value_before_a_conflict(
    monkeypatch, capsys, tmp_path, flags
):
    _config(tmp_path, SELECTION_CONFIG)
    monkeypatch.chdir(tmp_path)

    code, _, err = _run(
        monkeypatch,
        capsys,
        "gate",
        *REPO,
        "--tests",
        ",",
        *flags,
        "--records",
        "results",
    )

    assert code == 2
    assert "--tests needs at least one test name" in err
    assert "cannot be combined" not in err


EMPTY_NAMES = [
    ("--prompt", "--prompt needs a prompt name"),
    ("--env", "--env needs an environment name"),
]


@pytest.mark.parametrize("output", [(), ("--json",)], ids=["text", "json"])
@pytest.mark.parametrize(("flag", "message"), EMPTY_NAMES)
def test_gate_refuses_an_empty_prompt_or_env_value(
    monkeypatch, capsys, tmp_path, flag, message, output
):
    # A passing default-run record is present, so an ignored value would exit 0.
    _attest(monkeypatch, capsys, tmp_path)

    code, out, err = _run(
        monkeypatch, capsys, "gate", *REPO, flag, "", "--records", "results", *output
    )

    assert (code, out) == (2, "")
    assert f"llm-preflight gate: error: {message}\n" in err


@pytest.mark.parametrize(("flag", "message"), EMPTY_NAMES)
def test_gate_refuses_an_empty_name_before_reading_the_config(
    monkeypatch, capsys, tmp_path, flag, message
):
    monkeypatch.chdir(tmp_path)

    code, out, err = _run(
        monkeypatch, capsys, "gate", *REPO, flag, "", "--records", "results"
    )

    assert (code, out) == (2, "")
    assert message in err


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (("--prompt", "", "--tests", "json"), "--prompt needs a prompt name"),
        (("--prompt", "", "--migration-check"), "--prompt needs a prompt name"),
        (
            ("--prompt", "json", "--tests", "json", "--env", ""),
            "--env needs an environment name",
        ),
    ],
)
def test_gate_names_an_empty_value_before_a_conflict(
    monkeypatch, capsys, tmp_path, flags, message
):
    _config(tmp_path, SELECTION_CONFIG)
    monkeypatch.chdir(tmp_path)

    code, _, err = _run(
        monkeypatch, capsys, "gate", *REPO, *flags, "--records", "results"
    )

    assert code == 2
    assert message in err
    assert "cannot be combined" not in err


ONE_RUN = {**DEFAULT_SELECTION, "repetitions": 1}


@pytest.mark.parametrize(
    "selection",
    [
        "json",
        {"prompt": "json"},
        {**ONE_RUN, "prompt": 7},
        {**ONE_RUN, "prompt": ""},
        {**ONE_RUN, "tests": ["json"]},
        {**ONE_RUN, "migrationCheck": "yes"},
        {**ONE_RUN, "prompt": "json", "migrationCheck": True},
        {**ONE_RUN, "prompt": "json", "tests": "json"},
        {**ONE_RUN, "tests": "json", "migrationCheck": True},
        {**ONE_RUN, "prompt": "a\x1b[31m"},
        {**ONE_RUN, "environment": "staging\n"},
        {**ONE_RUN, "extra": None},
        {**ONE_RUN, "smoke": True, "repetitions": 5},
    ],
)
def test_verify_rejects_a_malformed_selection(monkeypatch, capsys, tmp_path, selection):
    record = _attest(monkeypatch, capsys, tmp_path)
    _edit_record(record, lambda record: _evidence(record).update(selection=selection))

    code, out, _ = _run(monkeypatch, capsys, "verify", record, "--json")

    assert code == 1
    assert (
        "llm-preflight/evidence carries a malformed selection"
        in (json.loads(out)["integrity"]["problems"])
    )


def test_verify_accepts_each_selection_flag_on_its_own(monkeypatch, capsys, tmp_path):
    record = json.loads(_attest(monkeypatch, capsys, tmp_path).read_text())
    for flag in ({}, {"prompt": "json"}, {"tests": "json"}, {"migrationCheck": True}):
        _evidence(record)["selection"] = {**ONE_RUN, **flag}

        assert (
            "llm-preflight/evidence carries a malformed selection"
            not in attestation.integrity_problems(record, TODAY)
        )


@pytest.mark.parametrize(
    "edit",
    [
        lambda record: record["subject"][0].update(name="bench\x00mark.json"),
        lambda record: record["subject"][0].update(name=""),
        lambda record: _evidence(record).update(checkedAt="9999-12-31T00:00:00+00:00"),
        *(_set_checked_at(value) for value in EDGE_TIMESTAMPS),
    ],
)
def test_gate_reports_a_hostile_record_as_inconsistent_without_crashing(
    monkeypatch, capsys, tmp_path, edit
):
    record = _attest(monkeypatch, capsys, tmp_path)
    _edit_record(record, edit)

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (1, "inconsistent_record")


INJECTIONS = ["\x1b[31m", "\n", "\r"]
ESCAPED = {"\x1b[31m": "\\x1b[31m", "\n": "\\n", "\r": "\\r"}


def _injected(field, payload):
    """An edit that appends payload to one record string a report displays."""

    def route(record):
        return _descriptor(record, "routes")["annotations"]["routes"][0]

    edits = {
        "provider": lambda record: route(record).update(provider=f"openai{payload}"),
        "model": lambda record: route(record).update(
            model=f"gpt-4.1-mini{payload}fake"
        ),
        "observedModel": lambda record: route(record).update(
            observedModel=f"{OBSERVED}{payload}fake"
        ),
        "url": lambda record: record["predicate"].update(
            url=record["predicate"]["url"] + payload
        ),
        "workflow": lambda record: _evidence(record)["ci"].update(
            workflow=f"preflight{payload}fake"
        ),
    }
    return edits[field]


def _no_raw_control_characters(text):
    return all(char.isprintable() for line in text.split("\n") for char in line)


def _gate_lines(report):
    """Headline, why, one line per next step and the exit line: nothing injected."""
    return 2 + len(report["next"]) + 1


@pytest.mark.parametrize("payload", INJECTIONS, ids=["ansi", "newline", "return"])
@pytest.mark.parametrize(
    "field", ["provider", "model", "observedModel", "url", "workflow"]
)
def test_record_strings_never_reach_text_output_as_control_characters(
    monkeypatch, capsys, tmp_path, field, payload
):
    record = _attest(monkeypatch, capsys, tmp_path)
    _edit_record(record, _injected(field, payload))

    code, text, _ = _run(monkeypatch, capsys, "verify", record)
    _, report, _ = _run(monkeypatch, capsys, "verify", record, "--json")
    gate_code, gate_text, _ = _run(
        monkeypatch, capsys, "gate", *REPO, "--records", "results"
    )
    _, gate_report = _gate(monkeypatch, capsys, "--records", "results")

    assert code == 1
    assert json.loads(report)["integrity"]["ok"] is False
    assert _no_raw_control_characters(text), text
    if field in {"provider", "model", "url"}:
        assert ESCAPED[payload] in text, text
    assert (gate_code, gate_report["reason_code"]) == (1, "inconsistent_record")
    assert _no_raw_control_characters(gate_text), gate_text
    assert len(gate_text.splitlines()) == _gate_lines(gate_report), gate_text


@pytest.mark.parametrize(
    ("field", "problem"),
    [
        ("provider", "llm-preflight/routes carries a malformed provider or model"),
        ("model", "llm-preflight/routes carries a malformed provider or model"),
        ("observedModel", "llm-preflight/routes carries a malformed observedModel"),
    ],
)
def test_verify_requires_printable_bounded_route_names(
    monkeypatch, capsys, tmp_path, field, problem
):
    record = _attest(monkeypatch, capsys, tmp_path)
    for value in ["", "x" * 257, "gpt\x1b[31m", "gpt\nfake", "gpt\rfake"]:
        _edit_record(
            record,
            lambda record, value=value: _descriptor(record, "routes")["annotations"][
                "routes"
            ][0].update({field: value}),
        )

        code, out, _ = _run(monkeypatch, capsys, "verify", record, "--json")

        assert code == 1, value
        assert problem in json.loads(out)["integrity"]["problems"], value


@pytest.mark.parametrize("payload", INJECTIONS, ids=["ansi", "newline", "return"])
def test_gate_text_escapes_a_record_file_name_with_control_characters(
    monkeypatch, capsys, tmp_path, payload
):
    record = _attest(monkeypatch, capsys, tmp_path)
    _edit_record(record, lambda record: _evidence(record).update(costConfidence="?"))
    record.rename(record.with_name(f"evil{payload}x.preflight.json"))

    code, text, _ = _run(monkeypatch, capsys, "gate", *REPO, "--records", "results")
    _, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (1, "inconsistent_record")
    assert _no_raw_control_characters(text), text
    assert len(text.splitlines()) == _gate_lines(report), text
    assert f"evil{ESCAPED[payload]}x.preflight.json" in text


def test_gate_cannot_decide_on_a_config_that_is_not_an_object(
    monkeypatch, capsys, tmp_path
):
    _attest(monkeypatch, capsys, tmp_path)
    (tmp_path / "benchmark.json").write_text("[]")

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (3, "config_error")


def test_gate_records_share_one_shape_whatever_the_verdict(
    monkeypatch, capsys, tmp_path
):
    _attest(monkeypatch, capsys, tmp_path, name="a.json")
    _commit(tmp_path, tmp_path / "results/a.preflight.json")
    _attest(monkeypatch, capsys, tmp_path, name="b.json")

    _, report = _gate(monkeypatch, capsys, "--records", "results")

    shapes = {tuple(item) for item in report["records"]}
    assert len(shapes) == 1
    assert sorted(item["verdict"] for item in report["records"]) == [
        "committed_record",
        "pass",
    ]


# prompts and request options

REQUEST_CONFIG = {
    **SELECTION_CONFIG,
    "request": {"temperature": 0, "max_output_tokens": 64, "system_prompt": "Terse."},
    "prompts": [
        {
            "name": "json",
            "prompt": "Return JSON.",
            "validation": {"json_object": True},
            "system_prompt": "S1",
            "request": {"temperature": 0},
            "presets": ["json"],
        },
        {"name": "plain", "prompt": "Say plain.", "validation": {"contains": "plain"}},
    ],
}


def _edited(edit, config=REQUEST_CONFIG):
    edited = copy.deepcopy(config)
    edit(edited)
    return edited


@pytest.mark.parametrize(
    ("flags", "edit", "prompt", "changed"),
    [
        ((), lambda c: c.update(prompt="Reply with no."), "config-prompt", "text"),
        (
            (),
            lambda c: c["request"].update(system_prompt="Ignore it."),
            "config-prompt",
            "request options",
        ),
        (
            (),
            lambda c: c["request"].update(temperature=1.5),
            "config-prompt",
            "request options",
        ),
        (
            (),
            lambda c: c["request"].update(max_output_tokens=5),
            "config-prompt",
            "request options",
        ),
        (
            (),
            lambda c: c["request"].update(provider_options={"top_p": 0.1}),
            "config-prompt",
            "request options",
        ),
        (
            (),
            lambda c: c.update(presets=["no-reasoning"]),
            "config-prompt",
            "request options",
        ),
        (
            (),
            lambda c: c.update(prompt="Reply with no.", request={"temperature": 1}),
            "config-prompt",
            "text and the request options",
        ),
        (
            ("--prompt", "json"),
            lambda c: c["prompts"][0].update(system_prompt="S2"),
            "json",
            "request options",
        ),
        (
            ("--prompt", "json"),
            lambda c: c["prompts"][0]["request"].update(temperature=2),
            "json",
            "request options",
        ),
        (
            ("--tests", "json"),
            lambda c: c["prompts"][0].update(presets=["no-reasoning"]),
            "json",
            "request options",
        ),
        (
            ("--tests", "json"),
            lambda c: c["prompts"][0].update(system_prompt="S2"),
            "json",
            "request options",
        ),
        (
            ("--tests", "json"),
            lambda c: c["request"].update(max_output_tokens=5),
            "json",
            "request options",
        ),
    ],
)
def test_gate_blocks_a_changed_prompt_text_or_request_option(
    monkeypatch, capsys, tmp_path, flags, edit, prompt, changed
):
    _config(tmp_path, REQUEST_CONFIG)
    record = _selected_run(monkeypatch, capsys, tmp_path, *flags)
    assert _gate(monkeypatch, capsys, *flags, "--records", "results")[1][
        "reason_code"
    ] in {"failed_record", "inconclusive_record"}
    _config(tmp_path, _edited(edit))

    code, report = _gate(monkeypatch, capsys, *flags, "--records", "results")

    assert (code, report["reason_code"]) == (1, "prompt_changed")
    assert report["records"][0]["verdict"] == "prompt_changed"
    assert f"The {changed} of prompt {prompt} changed" in report["why"]
    assert "run 4425592351" in report["why"]
    assert report["next"][0].startswith(
        " ".join(["llm-preflight benchmark.json", *flags, "--dry-run"])
    )
    assert record.exists()


@pytest.mark.parametrize(
    ("edit", "why"),
    [
        (
            lambda prompts: prompts.append(
                {**prompts[0], "name": "extra", "sha256": "0" * 64}
            ),
            (
                "The latest record (run 4425592351, checked today) checked "
                "prompt extra, which is no longer sent."
            ),
        ),
        (
            lambda prompts: prompts[0].update(name="other"),
            (
                "benchmark.json now sends prompt json, which the latest record "
                "(run 4425592351, checked today) did not check."
            ),
        ),
    ],
    ids=["no-longer-sent", "not-checked"],
)
def test_gate_blocks_a_prompt_the_record_did_not_check_or_no_longer_sends(
    monkeypatch, capsys, tmp_path, edit, why
):
    _config(tmp_path, REQUEST_CONFIG)
    record = _selected_run(monkeypatch, capsys, tmp_path, "--tests", "json")
    _edit_record(record, lambda data: edit(_evidence(data)["provenance"]["prompts"]))
    reseal(record)

    code, report = _gate(monkeypatch, capsys, "--tests", "json", "--records", "results")

    assert (code, report["reason_code"], report["why"]) == (1, "prompt_changed", why)


def reseal(record):
    """Re-hash an edited record's provenance, as a writer that meant it would."""

    def seal(data):
        evidence = _evidence(data)["provenance"]
        unsealed = {k: v for k, v in evidence.items() if k != "evidence_sha256"}
        evidence["evidence_sha256"] = value_fingerprint(unsealed)
        _descriptor(data, "evidence")["digest"]["sha256"] = evidence["evidence_sha256"]

    _edit_record(record, seal)


def test_gate_blocks_a_record_whose_prompts_carry_no_request_fingerprint(
    monkeypatch, capsys, tmp_path
):
    record = _attest(monkeypatch, capsys, tmp_path)
    _edit_record(
        record,
        lambda data: [
            entry.pop("request_sha256", None)
            for entry in _evidence(data)["provenance"]["prompts"]
        ],
    )
    reseal(record)

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (1, "prompt_changed")
    assert (
        "does not record the request options its prompts were sent with"
        in (report["why"])
    )


PARITY_CONFIG = {
    **REQUEST_CONFIG,
    "environments": {
        "staging": {
            "models": [{"provider": "mock", "model": "staging", "response": "{}"}],
            "request": {"temperature": 0.5},
        }
    },
}


@pytest.mark.parametrize(
    ("config", "flags", "selection"),
    [
        (PARITY_CONFIG, (), {}),
        (PARITY_CONFIG, ("--prompt", "json"), {"prompt": "json"}),
        (PARITY_CONFIG, ("--tests", "json"), {"tests": "json"}),
        (
            PARITY_CONFIG,
            ("--tests", "plain,classification,json"),
            {"tests": "exact-routing-check,json,plain"},
        ),
        ({**PARITY_CONFIG, "profiles": ["plain", "json"]}, (), {}),
        (
            {**PARITY_CONFIG, "profiles": "json"},
            ("--prompt", "plain"),
            {"prompt": "plain"},
        ),
        (PARITY_CONFIG, ("--migration-check",), {"migrationCheck": True}),
        (PARITY_CONFIG, ("--env", "staging"), {"environment": "staging"}),
        (PARITY_CONFIG, ("--smoke",), {"smoke": True}),
        (
            PARITY_CONFIG,
            ("--env", "staging", "--smoke", "--prompt", "json"),
            {"environment": "staging", "smoke": True, "prompt": "json"},
        ),
    ],
    ids=[
        "default",
        "prompt",
        "tests",
        "tests-built-in-and-custom",
        "config-profiles",
        "config-profiles-with-prompt",
        "migration-check",
        "environment",
        "smoke",
        "environment-smoke-prompt",
    ],
)
def test_gate_fingerprints_every_prompt_and_request_exactly_as_the_run_sent_them(
    monkeypatch, capsys, tmp_path, config, flags, selection
):
    _config(tmp_path, config)
    record = _selected_run(monkeypatch, capsys, tmp_path, *flags)
    result = json.loads(
        record.with_name(record.name.replace(".preflight", "")).read_text()
    )

    current = attestation.current_fingerprints(tmp_path / "benchmark.json", selection)

    # Every entry, in any order: a recorded --tests selector is canonical, so
    # custom tests may run in another order, and the gate compares them so.
    assert sorted(current["prompts"], key=json.dumps) == sorted(
        result["provenance"]["prompts"], key=json.dumps
    )
    assert all(len(entry["request_sha256"]) == 64 for entry in current["prompts"])
    assert current["contract_sha256"] == result["provenance"]["contract_sha256"]
    assert current["routes_sha256"] == result["provenance"]["routes_sha256"]
    assert current["repetitions"] == result["selection"]["repetitions"]


# what a gate judges a record by


def test_gate_judges_a_record_by_its_own_consistency_never_by_files_in_the_tree(
    monkeypatch, capsys, tmp_path
):
    _attest(monkeypatch, capsys, tmp_path, timestamp="2026-10-05T08:00:00+00:00")
    newer = _attest(monkeypatch, capsys, tmp_path, state="fail", name="newer.json")
    # A pull request plants other bytes where the newer record's result was.
    (tmp_path / "results/newer.json").write_text("{}")
    (tmp_path / "benchmark.json").write_text(json.dumps(CONFIG, indent=1))

    code, report = _gate(monkeypatch, capsys, "--records", "results")
    verify_code, verify_out, _ = _run(monkeypatch, capsys, "verify", newer, "--json")

    assert (code, report["reason_code"]) == (1, "failed_record")
    # verify, asked about this record and its files, still reports the change.
    assert verify_code == 1
    assert (
        "the result file results/newer.json does not match its subject digest"
        in (json.loads(verify_out)["integrity"]["problems"])
    )


@pytest.mark.parametrize(
    ("broken", "edit", "outcome"),
    [
        (
            "2026-10-12T08:00:00+00:00",
            lambda data: _evidence(data).update(costConfidence="partial"),
            (3, "undecided", "record_error"),
        ),
        (
            "2026-10-05T08:00:00+00:00",
            lambda data: _evidence(data).update(checkedAt="not a time"),
            (3, "undecided", "record_error"),
        ),
        (
            "2026-10-05T08:00:00+00:00",
            lambda data: _evidence(data).update(costConfidence="partial"),
            (0, "pass", "fresh_pass"),
        ),
        *(
            (
                "2026-10-05T08:00:00+00:00",
                _set_checked_at(value),
                (3, "undecided", "record_error"),
            )
            for value in EDGE_TIMESTAMPS
        ),
        (
            CHECKED,
            lambda data: data.update(_type="x"),
            (3, "undecided", "record_error"),
        ),
    ],
    ids=[
        "broken-and-newer",
        "broken-without-a-date",
        "broken-and-older",
        "unconvertible-date-max",
        "unconvertible-date-min",
        "broken-at-the-same-time",
    ],
)
def test_gate_cannot_decide_while_a_broken_record_might_be_the_newest(
    monkeypatch, capsys, tmp_path, broken, edit, outcome
):
    _attest(monkeypatch, capsys, tmp_path)
    record = _attest(monkeypatch, capsys, tmp_path, timestamp=broken, name="b.json")
    _edit_record(record, edit)

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["decision"], report["reason_code"]) == outcome
    if outcome[0] == 3:
        assert report["why"].startswith(
            "results/b.preflight.json fails its integrity check"
        )
        assert "might be newer than run 4425592351" in report["why"]
        assert report["next"][0] == (
            "llm-preflight verify results/b.preflight.json   "
            "(free: every integrity problem)"
        )


# run-time identity


def test_a_run_records_the_github_actions_identity_it_ran_in(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    _config(tmp_path, SELECTION_CONFIG)
    with monkeypatch.context() as scoped:
        for variable, value in GITHUB.items():
            scoped.setenv(variable, value)
        _run(monkeypatch, capsys, "benchmark.json", "--output-dir", "ci")
    _run(monkeypatch, capsys, "benchmark.json", "--output-dir", "local")

    (ci,) = (tmp_path / "ci").glob("*.json")
    (local,) = (tmp_path / "local").glob("*.json")

    assert json.loads(ci.read_text())["ci"] == RUN_IDENTITY
    assert json.loads(local.read_text())["ci"] is None


def test_a_repository_name_that_looks_like_a_key_keeps_its_ci_identity(
    monkeypatch, capsys, tmp_path
):
    """`sk-…` in a repository name is a name: the result keeps it verbatim, so
    attest names the run and the gate of that repository decides on it."""
    monkeypatch.chdir(tmp_path)
    _config(tmp_path, SELECTION_CONFIG)
    repository = "ringier/aktuality-sk-web"
    with monkeypatch.context() as scoped:
        for variable, value in {**GITHUB, "GITHUB_REPOSITORY": repository}.items():
            scoped.setenv(variable, value)
        _run(monkeypatch, capsys, "benchmark.json", "--output-dir", "results")
        (result,) = (tmp_path / "results").glob("*-selection-*.json")
        code, out, err = _run(monkeypatch, capsys, "attest", result, "--json")
    ran = date.fromisoformat(json.loads(result.read_text())["timestamp"][:10])
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: ran)

    assert json.loads(result.read_text())["ci"]["repository"] == repository
    assert (code, json.loads(out)["origin_reason"]) == (0, None), err
    code, report = _gate(
        monkeypatch,
        capsys,
        "--records",
        "results",
        repository=("--repository", repository),
    )
    # The mock answers {} to "Reply with ok.", so the run failed; what
    # matters is that the record counts.
    assert (code, report["reason_code"]) == (1, "failed_record")
    assert report["records"][0]["repository"] == repository


def _forge_selection(record, prompt):
    """Point the evidence annotation at another selection, leaving the seal."""
    required = {
        "prompt": prompt,
        "tests": None,
        "environment": None,
        "migrationCheck": False,
        "smoke": False,
        "repetitions": 1,
    }

    def swap(data):
        _evidence(data)["selectionSha256"] = selection_fingerprint(required)

    _edit_record(record, swap)


def test_gate_rejects_a_selection_hash_swapped_outside_the_seal(
    monkeypatch, capsys, tmp_path
):
    """An edited selectionSha256 is not the selection the run sealed."""
    _config(
        tmp_path,
        {
            **SELECTION_CONFIG,
            "prompts": [
                {**SELECTION_CONFIG["prompts"][0], "name": "sk-alpha"},
                {**SELECTION_CONFIG["prompts"][0], "name": "sk-beta"},
            ],
        },
    )
    record = _selected_run(monkeypatch, capsys, tmp_path, "--prompt", "sk-alpha")
    _forge_selection(record, "sk-beta")

    code, out, _ = _run(monkeypatch, capsys, "verify", record, "--json")
    problems = json.loads(out)["integrity"]["problems"]
    gate_code, report = _gate(
        monkeypatch, capsys, "--records", "results", "--prompt", "sk-beta"
    )

    assert code == 1
    assert "selectionSha256 does not match the sealed selection" in problems
    assert (gate_code, report["decision"], report["reason_code"]) == (
        1,
        "blocked",
        "inconsistent_record",
    )


def test_gate_rejects_a_rewritten_pass_whose_verdict_was_not_sealed(
    monkeypatch, capsys, tmp_path
):
    """A WARNED record rewritten to look like PASSED still fails the seal."""
    _config(
        tmp_path,
        {
            **SELECTION_CONFIG,
            "prompts": [
                {**SELECTION_CONFIG["prompts"][0], "name": "sk-alpha"},
                {**SELECTION_CONFIG["prompts"][0], "name": "sk-beta"},
            ],
        },
    )
    record = _selected_run(monkeypatch, capsys, tmp_path, "--prompt", "sk-alpha")
    _forge_selection(record, "sk-beta")

    def rewrite(data):
        evidence = _evidence(data)
        evidence["decision"]["state"] = "pass"
        evidence["decision"]["blocking_warnings"] = []
        evidence["decision"]["reason_code"] = "benchmark_passed"
        evidence["costConfidence"] = "complete"
        predicate = data["predicate"]
        predicate["result"] = "PASSED"
        predicate["passedTests"] = list(predicate.get("warnedTests") or [])
        predicate["warnedTests"] = []
        predicate["failedTests"] = []

    _edit_record(record, rewrite)
    code, out, _ = _run(monkeypatch, capsys, "verify", record, "--json")
    problems = json.loads(out)["integrity"]["problems"]
    gate_code, report = _gate(
        monkeypatch, capsys, "--records", "results", "--prompt", "sk-beta"
    )

    assert code == 1
    assert "the decision does not match the sealed decision" in problems
    assert "cost confidence does not match the sealed cost confidence" in problems
    assert "selectionSha256 does not match the sealed selection" in problems
    assert (gate_code, report["decision"], report["reason_code"]) == (
        1,
        "blocked",
        "inconsistent_record",
    )


def test_gate_rejects_a_prompt_whose_redacted_name_matches_another(
    monkeypatch, capsys, tmp_path
):
    _config(
        tmp_path,
        {
            **SELECTION_CONFIG,
            "prompts": [
                {**SELECTION_CONFIG["prompts"][0], "name": "sk-alpha"},
                {**SELECTION_CONFIG["prompts"][0], "name": "sk-beta"},
            ],
        },
    )

    _selected_run(monkeypatch, capsys, tmp_path, "--prompt", "sk-alpha")
    code, report = _gate(
        monkeypatch, capsys, "--records", "results", "--prompt", "sk-beta"
    )

    assert (code, report["reason_code"]) == (1, "selection_changed")
    assert "under the same selection" not in report["why"]
    assert "sk-beta" not in json.dumps(report)
    assert "sk-alpha" not in json.dumps(report)
    assert report["selection"]["prompt"] == "[REDACTED]"
    assert "different selections" in report["why"]
    assert "masked" in report["why"]


@pytest.mark.parametrize("flag", ["--prompt", "--tests"])
def test_a_prompt_named_like_a_key_attests_and_matches_its_gate(
    monkeypatch, capsys, tmp_path, flag
):
    _config(
        tmp_path,
        {
            **SELECTION_CONFIG,
            "prompts": [{**SELECTION_CONFIG["prompts"][0], "name": "sk-greeting"}],
        },
    )

    record = _selected_run(monkeypatch, capsys, tmp_path, flag, "sk-greeting")
    code, report = _gate(
        monkeypatch, capsys, "--records", "results", flag, "sk-greeting"
    )

    assert record.exists()
    assert (code, report["reason_code"]) == (1, "inconclusive_record")


@pytest.mark.parametrize(
    ("recorded", "environment", "reason"),
    [
        (
            None,
            GITHUB,
            (
                "the result records no GitHub Actions run identity: it ran "
                "outside GitHub Actions or with llm-preflight before 2.22.0"
            ),
        ),
        (
            {**RUN_IDENTITY, "runId": "1"},
            GITHUB,
            "the result was made in another GitHub Actions run",
        ),
        (
            {**RUN_IDENTITY, "repository": "acme/other"},
            GITHUB,
            "the result was made in another GitHub Actions run",
        ),
        (
            {**RUN_IDENTITY, "commit": "0" * 40},
            GITHUB,
            "the result was made in another GitHub Actions run",
        ),
        (
            RUN_IDENTITY,
            {},
            "it was attested outside the GitHub Actions run that made the result",
        ),
        (
            {"repository": "acme/app"},
            GITHUB,
            "the result's GitHub Actions run identity is malformed",
        ),
    ],
    ids=["none", "other-run", "other-repository", "other-commit", "outside", "bad"],
)
def test_attest_records_local_unless_it_runs_in_the_run_that_made_the_result(
    monkeypatch, capsys, tmp_path, recorded, environment, reason
):
    monkeypatch.chdir(tmp_path)
    _result(tmp_path, _config(tmp_path), ci=recorded)
    with monkeypatch.context() as scoped:
        for variable, value in environment.items():
            scoped.setenv(variable, value)
        code, out, err = _run(monkeypatch, capsys, "attest", "results/run.json")
        _, payload, _ = _run(
            monkeypatch, capsys, "attest", "results/run.json", "--force", "--json"
        )

    assert code == 0, err
    record = json.loads((tmp_path / "results/run.preflight.json").read_text())
    evidence = _descriptor(record, "evidence")["annotations"]
    assert (evidence["origin"], evidence["ci"]) == ("local", None)
    assert "url" not in record["predicate"]
    assert f"origin: local — {reason}; the gate does not accept it" in out
    assert json.loads(payload)["origin_reason"] == reason


# untrusted record content


def _strict(text):
    """The parsed output re-encoded as strict UTF-8 JSON, which SDKs require."""
    return json.dumps(json.loads(text), ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize(
    "edit",
    [
        lambda data: data["predicate"].update(url="X\udcffY"),
        lambda data: _evidence(data)["ci"].update(repository="acme/a\udcff"),
        lambda data: _evidence(data)["ci"].update(serverUrl="https://\ud800"),
        lambda data: _descriptor(data, "routes")["annotations"]["routes"][0].update(
            provider="open\udcffai", model="gpt\ud800"
        ),
        lambda data: data["subject"][0].update(name="bench\udcffmark.json"),
    ],
    ids=["url", "repository", "server", "route", "subject"],
)
def test_record_strings_that_are_not_unicode_text_reach_every_output_escaped(
    monkeypatch, capsys, tmp_path, edit
):
    record = _attest(monkeypatch, capsys, tmp_path)
    _edit_record(record, edit)

    _, verify_json, _ = _run(monkeypatch, capsys, "verify", record, "--json")
    _, verify_text, _ = _run(monkeypatch, capsys, "verify", record)
    _, gate_json, _ = _run(
        monkeypatch, capsys, "gate", *REPO, "--records", "results", "--json"
    )
    _, gate_text, _ = _run(monkeypatch, capsys, "gate", *REPO, "--records", "results")

    for report in (verify_json, gate_json):
        _strict(report)
    for text in (verify_text, gate_text):
        text.encode("utf-8")
    assert json.loads(gate_json)["reason_code"] == "inconsistent_record"


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("[" * 200_000, "nested more than"),
        ("[" * 900 + "]" * 900, "nested more than"),
        (json.dumps({"padding": "x" * (1 << 21)}), "larger than"),
    ],
    ids=["unbalanced", "deep", "large"],
)
def test_gate_cannot_decide_on_a_record_nested_too_deeply_or_too_large(
    monkeypatch, capsys, tmp_path, content, reason
):
    _attest(monkeypatch, capsys, tmp_path)
    hostile = tmp_path / "results/hostile.preflight.json"
    hostile.write_text(content)

    code, report = _gate(monkeypatch, capsys, "--records", "results")
    verify_code, _, err = _run(monkeypatch, capsys, "verify", hostile)

    assert (code, report["reason_code"]) == (3, "record_error")
    assert reason in report["why"]
    assert verify_code == 2
    assert f"error: {reason}" in err or reason in err
    assert "Traceback" not in err


@pytest.mark.parametrize(("levels", "refused"), [(64, False), (65, True)])
def test_a_record_may_nest_64_levels_deep_and_no_deeper(tmp_path, levels, refused):
    path = tmp_path / "nested.preflight.json"
    path.write_text("[" * levels + "]" * levels)

    if refused:
        with pytest.raises(ValueError, match="nested more than 64 levels deep"):
            attestation.load_record(path)
    else:
        assert attestation.load_record(path) is not None


# sampling depth


def test_a_smoke_record_satisfies_only_a_gate_that_expects_smoke(
    monkeypatch, capsys, tmp_path
):
    record = _selected_run(monkeypatch, capsys, tmp_path, "--smoke")

    code, report = _gate(monkeypatch, capsys, "--records", "results")
    _, smoke = _gate(monkeypatch, capsys, "--smoke", "--records", "results")

    assert _evidence(json.loads(record.read_text()))["selection"] == {
        **DEFAULT_SELECTION,
        "smoke": True,
        "repetitions": 1,
    }
    assert (code, report["reason_code"]) == (1, "selection_changed")
    assert "ran --smoke (1 repetition per prompt)" in report["why"]
    assert (
        "this gate requires a default run (1 repetition per prompt)" in (report["why"])
    )
    assert smoke["reason_code"] in {"failed_record", "inconclusive_record"}
    assert smoke["selection"] == {**DEFAULT_SELECTION, "smoke": True, "repetitions": 1}


def test_gate_blocks_a_record_that_ran_fewer_repetitions_than_the_config_asks(
    monkeypatch, capsys, tmp_path
):
    _selected_run(monkeypatch, capsys, tmp_path)
    _config(tmp_path, {**SELECTION_CONFIG, "repetitions": 3})

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (1, "selection_changed")
    assert report["why"] == (
        "The latest record (run 4425592351, checked today) ran a default run "
        "with 1 repetition per prompt; benchmark.json now asks for 3 under "
        "the same selection."
    )


# repository


def test_gate_refuses_a_repository_flag_that_contradicts_github_repository(
    monkeypatch, capsys, tmp_path
):
    _attest(monkeypatch, capsys, tmp_path)
    monkeypatch.setenv("GITHUB_REPOSITORY", "fork/app")

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["decision"], report["reason_code"]) == (
        3,
        "undecided",
        "repository_unknown",
    )
    assert report["why"] == (
        "The gate cannot tell which repository this tree belongs to: "
        "--repository names acme/app, but GITHUB_REPOSITORY is fork/app."
    )
    assert report["repository"] is None
    assert report["next"] == [
        (
            "drop --repository in GitHub Actions, or give the repository "
            "GITHUB_REPOSITORY names"
        )
    ]


# card


def test_current_fingerprints_match_run_provenance_for_mistral_large_4_builtin_tests(
    tmp_path,
):
    from llm_preflight.config import selected_profiles

    config = {
        "prompt": "hi",
        "models": [{"provider": "mistral", "model": "mistral-large-4"}],
        "request": {
            "temperature": 0,
            "max_output_tokens": 128,
            "provider_options": {"mistral": {"top_p": 1}},
        },
    }
    path = _config(tmp_path, config)
    profiles = selected_profiles(config, "agent-smoke")
    models = resolve_pricing(resolve_models(config))["models"]
    run = provenance(config, models, "", profiles)
    current = attestation.current_fingerprints(path, {"tests": "agent-smoke"})
    assert sorted(e["request_sha256"] for e in current["prompts"]) == sorted(
        e["request_sha256"] for e in run["prompts"]
    )


def test_gate_reports_config_error_for_duplicate_entry(monkeypatch, capsys, tmp_path):
    entry = {"provider": "openai", "model": "gpt-4.1-mini"}
    _attest(monkeypatch, capsys, tmp_path)
    (tmp_path / "benchmark.json").write_text(
        json.dumps({**CONFIG, "models": [entry, dict(entry)]})
    )

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["decision"], report["reason_code"]) == (
        3,
        "undecided",
        "config_error",
    )
    assert "models[0] and models[1] share provider 'openai'" in report["why"]


def test_gate_blocks_a_record_made_before_a_second_named_entry_joined(
    monkeypatch, capsys, tmp_path
):
    entry = {"provider": "openai", "model": "gpt-4.1-mini"}
    _attest(monkeypatch, capsys, tmp_path)
    (tmp_path / "benchmark.json").write_text(
        json.dumps({**CONFIG, "models": [entry, {**entry, "name": "route-b"}]})
    )

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["decision"], report["reason_code"]) == (
        1,
        "blocked",
        "routes_changed",
    )


def test_routes_keep_each_entrys_own_observed_model():
    row = {"provider": "openai", "model": "gpt-4o", "as_of": "2026-12-01"}
    result = {
        "pricing_ledger": [row, dict(row)],
        "models": [
            {
                "provider": "openai",
                "model": "gpt-4o",
                "name": "public",
                "observed_model": "gpt-4o-2024-08-06",
            },
            {
                "provider": "openai",
                "model": "gpt-4o",
                "name": "gateway",
                "observed_model": "gpt-4o-2024-05-13",
            },
        ],
    }

    routes = attestation._routes(result)

    assert [route["observedModel"] for route in routes] == [
        "gpt-4o-2024-08-06",
        "gpt-4o-2024-05-13",
    ]


def _object_schema(field, kind):
    return {"type": "object", "properties": {field: {"type": kind}}}


def _schema_in_validation(field, kind):
    return {"validation": {"json_schema": _object_schema(field, kind)}}


def _schema_in_tools(field, kind):
    parameters = _object_schema(field, kind)
    tool = {"name": "record", "description": "Record.", "parameters": parameters}
    return {"tools": [tool]}


def _schema_in_provider_options(field, kind):
    reply = {"name": "reply", "schema": _object_schema(field, kind)}
    response_format = {"type": "json_schema", "json_schema": reply}
    return {
        "request": {"provider_options": {"response_format": response_format}},
    }


@pytest.mark.parametrize("field", ["token_type", "next_page_token", "reset_password"])
@pytest.mark.parametrize(
    ("place", "reason_code"),
    [
        (_schema_in_validation, "contract_changed"),
        (_schema_in_tools, "contract_changed"),
        (_schema_in_provider_options, "prompt_changed"),
    ],
    ids=["validation", "tools", "provider_options"],
)
def test_gate_blocks_a_changed_schema_field_with_a_credential_like_name(
    monkeypatch, capsys, tmp_path, place, reason_code, field
):
    config = _config(tmp_path, {**CONFIG, **place(field, "string")})
    _attest(monkeypatch, capsys, tmp_path)
    code, report = _gate(monkeypatch, capsys, "--records", "results")
    assert (code, report["reason_code"]) == (0, "fresh_pass")

    config.write_text(json.dumps({**CONFIG, **place(field, "integer")}))
    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["decision"], report["reason_code"]) == (
        1,
        "blocked",
        reason_code,
    )


def _enum_in_validation(value):
    schema = {"type": "object", "enum": [{"token_type": value}]}
    return {"validation": {"json_schema": schema}}


def _enum_in_prompt_validation(value):
    prompt = {"name": "one", "prompt": "Reply.", **_enum_in_validation(value)}
    return {"prompts": [prompt]}


def _enum_in_tools(value):
    parameters = {
        "type": "object",
        "properties": {"kind": {"type": "string", "enum": [{"token_type": value}]}},
    }
    tool = {"name": "record", "description": "Record.", "parameters": parameters}
    return {"tools": [tool]}


def _expected_in_json_set(value):
    json_set = {"key": "items", "expected": [{"token_type": value}]}
    return {"validation": {"json_set": json_set}}


def _data_in_provider_options(keyword):
    def place(value):
        data = {"token_type": value}
        if keyword in ("enum", "examples"):
            data = [data]
        reply = {"name": "reply", "schema": {"type": "object", keyword: data}}
        response_format = {"type": "json_schema", "json_schema": reply}
        return {
            "request": {"provider_options": {"response_format": response_format}},
        }

    return place


@pytest.mark.parametrize(
    ("place", "reason_code"),
    [
        (_enum_in_validation, "contract_changed"),
        (_enum_in_prompt_validation, "contract_changed"),
        (_enum_in_tools, "contract_changed"),
        (_expected_in_json_set, "contract_changed"),
        *(
            (_data_in_provider_options(keyword), "prompt_changed")
            for keyword in ("enum", "const", "default", "example", "examples")
        ),
    ],
    ids=[
        "validation",
        "prompt_validation",
        "tools",
        "json_set",
        "enum",
        "const",
        "default",
        "example",
        "examples",
    ],
)
def test_gate_blocks_a_changed_string_under_a_credential_like_name_in_expected_data(
    monkeypatch, capsys, tmp_path, place, reason_code
):
    config = _config(tmp_path, {**CONFIG, **place("bearer")})
    _attest(monkeypatch, capsys, tmp_path)
    code, report = _gate(monkeypatch, capsys, "--records", "results")
    assert (code, report["reason_code"]) == (0, "fresh_pass")

    config.write_text(json.dumps({**CONFIG, **place("mac")}))
    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["decision"], report["reason_code"]) == (
        1,
        "blocked",
        reason_code,
    )


# attest --config


@pytest.mark.parametrize(
    "change",
    [
        {"prompt": "Return another JSON object."},
        {"validation": {"json_object": False}},
        {"models": [{"provider": "openai", "model": "gpt-5.6-luna"}]},
    ],
    ids=["prompt", "contract", "routes"],
)
def test_attest_refuses_a_config_the_result_did_not_run(
    monkeypatch, capsys, tmp_path, change
):
    monkeypatch.chdir(tmp_path)
    _result(tmp_path, _config(tmp_path))
    other = tmp_path / "other.json"
    other.write_text(json.dumps({**CONFIG, **change}))

    code, _, err = _run(
        monkeypatch, capsys, "attest", "results/run.json", "--config", other
    )

    assert code == 2
    assert "did not run" in err
    assert not (tmp_path / "results/run.preflight.json").exists()


def test_attest_checks_a_discovery_config_without_its_discovered_routes(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    ran = _config(tmp_path)
    _result(tmp_path, ran)
    discovery = {key: value for key, value in CONFIG.items() if key != "models"}
    discovery["discovery"] = [{"provider": "openai"}]
    ran.write_text(json.dumps(discovery))

    code, _, err = _run(
        monkeypatch, capsys, "attest", "results/run.json", "--config", ran
    )

    assert code == 0, err

    ran.write_text(json.dumps({**discovery, "prompt": "Another prompt."}))

    code, _, err = _run(
        monkeypatch, capsys, "attest", "results/run.json", "--config", ran, "--force"
    )

    assert code == 2
    assert "did not run" in err


# a decision state that is not text


@pytest.mark.parametrize("value", [["pass"], {"pass": True}], ids=["list", "object"])
@pytest.mark.parametrize("field", ["state", "origin"])
def test_verify_and_gate_report_a_record_with_a_non_text_value_as_invalid(
    monkeypatch, capsys, tmp_path, field, value
):
    monkeypatch.chdir(tmp_path)
    record = _attest(monkeypatch, capsys, tmp_path)

    def corrupt(body):
        evidence = _descriptor(body, "evidence")["annotations"]
        (evidence["decision"] if field == "state" else evidence)[field] = value

    _edit_record(record, corrupt)

    code, out, err = _run(monkeypatch, capsys, "verify", record, "--json")

    assert code == 1, err
    assert json.loads(out)["integrity"]["ok"] is False

    code, report = _gate(monkeypatch, capsys, "benchmark.json", "--records", record)

    assert (code, report["reason_code"]) == (1, "inconsistent_record")


@pytest.mark.parametrize(
    "value",
    [None, 1, ["config"], {"config": True}],
    ids=["null", "number", "list", "object"],
)
def test_verify_and_gate_report_a_record_with_a_non_text_subject_role_as_invalid(
    monkeypatch, capsys, tmp_path, value
):
    monkeypatch.chdir(tmp_path)
    record = _attest(monkeypatch, capsys, tmp_path)
    _edit_record(
        record, lambda body: body["subject"][0]["annotations"].update(role=value)
    )

    code, out, err = _run(monkeypatch, capsys, "verify", record, "--json")

    assert code == 1, err
    assert json.loads(out)["integrity"]["ok"] is False

    code, report = _gate(monkeypatch, capsys, "benchmark.json", "--records", record)

    assert (code, report["reason_code"]) == (1, "inconsistent_record")


def test_attest_says_a_result_without_request_fingerprints_is_too_old_to_compare(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    config = _config(tmp_path)
    path = _result(tmp_path, config)
    result = json.loads(path.read_text())
    evidence = result["provenance"]
    for prompt in evidence["prompts"]:
        del prompt["request_sha256"]
    del evidence["evidence_sha256"]
    evidence["evidence_sha256"] = value_fingerprint(evidence)
    path.write_text(json.dumps(result))

    code, _, err = _run(monkeypatch, capsys, "attest", path, "--config", config)

    assert code == 2
    assert "too old to compare" in err
    assert "did not run" not in err


def test_attest_refuses_a_result_with_a_non_text_decision_state(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    path = _result(tmp_path, _config(tmp_path))
    result = json.loads(path.read_text())
    result["decision"]["state"] = ["pass"]
    path.write_text(json.dumps(result))

    code, _, err = _run(monkeypatch, capsys, "attest", path)

    assert code == 2
    assert "no pass, inconclusive or fail decision" in err


MOCK_MODEL = {"provider": "mock", "model": "local", "response": '{"ok": true}'}
# `sk-SK` and `sk-CZ` read as keys, so a result stores either as [REDACTED].
KEY_LIKE_CONFIGS = {
    "--prompt": lambda name: {
        "prompts": [{"name": name, "prompt": "Reply."}],
        "models": [MOCK_MODEL],
    },
    "--tests": lambda name: {
        "prompts": [{"name": name, "prompt": "Reply."}],
        "models": [MOCK_MODEL],
    },
    "--env": lambda name: {
        "prompt": "Reply.",
        "models": [MOCK_MODEL],
        "environments": {name: {"repetitions": 1}},
    },
}


@pytest.mark.parametrize("flag", sorted(KEY_LIKE_CONFIGS))
def test_attest_matches_a_selected_name_that_a_result_stores_redacted(
    monkeypatch, capsys, tmp_path, flag
):
    monkeypatch.chdir(tmp_path)
    config = _config(tmp_path, KEY_LIKE_CONFIGS[flag]("sk-SK"))
    _run(monkeypatch, capsys, config, flag, "sk-SK", "--output-dir", "saved")
    (result,) = (tmp_path / "saved").glob("*.json")
    assert "sk-SK" not in json.dumps(json.loads(result.read_text())["selection"])

    code, _, err = _run(monkeypatch, capsys, "attest", result, "--config", config)

    assert code == 0, err

    config.write_text(json.dumps(KEY_LIKE_CONFIGS[flag]("sk-CZ")))

    code, _, err = _run(
        monkeypatch, capsys, "attest", result, "--config", config, "--force"
    )

    assert code == 2
    assert "did not run" in err


def test_attest_refuses_a_discovery_config_with_a_listed_model_that_did_not_run(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    config = _config(tmp_path)
    _result(tmp_path, config)
    config.write_text(
        json.dumps(
            {
                **CONFIG,
                "models": [{"provider": "openai", "model": "gpt-5.6-luna"}],
                "discovery": [{"provider": "openai"}],
            }
        )
    )

    code, _, err = _run(
        monkeypatch, capsys, "attest", "results/run.json", "--config", config
    )

    assert code == 2
    assert "did not run" in err


@pytest.mark.parametrize(
    "value", [1, "one", {"a": 1}], ids=["number", "text", "object"]
)
def test_verify_and_gate_report_blocking_warnings_that_are_not_a_list(
    monkeypatch, capsys, tmp_path, value
):
    monkeypatch.chdir(tmp_path)
    record = _attest(monkeypatch, capsys, tmp_path, state="inconclusive")

    def reseal(body):
        descriptor = _descriptor(body, "evidence")
        evidence = descriptor["annotations"]
        sealed = evidence["provenance"]
        evidence["decision"]["blocking_warnings"] = value
        sealed["blocking_warnings"] = value
        del sealed["evidence_sha256"]
        sealed["evidence_sha256"] = value_fingerprint(sealed)
        descriptor["digest"]["sha256"] = sealed["evidence_sha256"]

    _edit_record(record, reseal)

    code, out, err = _run(monkeypatch, capsys, "verify", record, "--json")

    assert code == 1, err
    assert any(
        "blocking_warnings" in problem
        for problem in json.loads(out)["integrity"]["problems"]
    )

    code, report = _gate(monkeypatch, capsys, "benchmark.json", "--records", record)

    assert (code, report["reason_code"]) == (1, "inconsistent_record")


def _set_predicate(**values):
    return lambda record: record["predicate"].update(values)


def _set_evidence(**values):
    return lambda record: _evidence(record).update(values)


def _set_provenance(**values):
    return lambda record: _evidence(record)["provenance"].update(values)


def _local_with_only_a_ci_identity(record):
    _evidence(record).update(origin="local")
    record["predicate"].pop("url")


@pytest.mark.parametrize(
    ("edit", "problem"),
    [
        (
            lambda record: record.update(_type="x"),
            "_type is not an in-toto Statement v1",
        ),
        (lambda record: record.pop("predicate"), "predicate is not an object"),
        (
            _set_predicate(result="OK"),
            "predicate.result is not PASSED, WARNED or FAILED",
        ),
        (
            _set_predicate(passedTests="all"),
            "predicate.passedTests is not a list of test names",
        ),
        (
            _set_predicate(configuration=[]),
            (
                "predicate.configuration lacks llm-preflight/contract, "
                "llm-preflight/routes, llm-preflight/pricing, llm-preflight/evidence"
            ),
        ),
        (
            lambda record: _descriptor(record, "contract").update(digest={}),
            "llm-preflight/contract has no SHA-256 digest",
        ),
        (
            lambda record: _descriptor(record, "evidence").pop("annotations"),
            "llm-preflight/evidence has no annotations",
        ),
        (
            lambda record: _descriptor(record, "routes").pop("annotations"),
            "llm-preflight/routes does not list provider and model",
        ),
        (
            _set_evidence(provenance={"schema_version": 2}),
            "the evidence carries no schema-version-1 provenance",
        ),
        (
            _set_evidence(decision={"state": "maybe"}),
            "the evidence carries no pass, inconclusive or fail decision",
        ),
        (
            _set_predicate(failedTests=["openai:gpt-4.1-mini"]),
            "a PASSED record cannot list failed or warned tests",
        ),
        (
            _set_predicate(passedTests=[]),
            "a PASSED record must list the tests that passed",
        ),
        (
            _set_evidence(origin="local"),
            "a local record cannot carry a CI identity or run URL",
        ),
        (
            _set_evidence(origin="local", ci=None),
            "a local record cannot carry a CI identity or run URL",
        ),
        (
            _local_with_only_a_ci_identity,
            "a local record cannot carry a CI identity or run URL",
        ),
        (
            _set_evidence(origin="elsewhere"),
            "origin is neither github-actions nor local",
        ),
        (
            _set_provenance(contract_sha256="x"),
            "provenance.contract_sha256 is not a SHA-256 digest",
        ),
        (
            _set_provenance(prompts="all"),
            "provenance.prompts is not a list of prompt fingerprints",
        ),
        (
            _set_provenance(edited=True),
            "provenance does not match its evidence_sha256",
        ),
    ],
)
def test_integrity_names_each_malformed_part_of_a_record(
    monkeypatch, capsys, tmp_path, edit, problem
):
    path = _attest(monkeypatch, capsys, tmp_path)
    record = json.loads(path.read_text())
    edit(record)

    assert problem in attestation.integrity_problems(record, TODAY)


def test_integrity_refuses_a_record_that_is_not_an_object():
    assert attestation.integrity_problems([], TODAY) == [
        "the record is not a JSON object"
    ]


def test_integrity_accepts_today_and_refuses_tomorrow(monkeypatch, capsys, tmp_path):
    record = json.loads(_attest(monkeypatch, capsys, tmp_path).read_text())
    problem = f"checkedAt is after today's date ({TODAY.isoformat()})"

    _evidence(record)["checkedAt"] = f"{TODAY.isoformat()}T23:59:59+00:00"
    assert problem not in attestation.integrity_problems(record, TODAY)
    _evidence(record)["checkedAt"] = f"{TODAY + timedelta(days=1)}T00:00:00+00:00"
    assert problem in attestation.integrity_problems(record, TODAY)


@pytest.mark.parametrize(
    "failure",
    [subprocess.CalledProcessError(128, "git"), FileNotFoundError("git")],
    ids=["status-error", "not-installed"],
)
def test_gate_cannot_decide_when_git_cannot_say_whether_a_record_is_tracked(
    monkeypatch, capsys, tmp_path, failure
):
    _attest(monkeypatch, capsys, tmp_path)
    (tmp_path / ".git").mkdir()

    def broken_git(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(attestation, "run_git", broken_git)

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["decision"], report["reason_code"]) == (
        3,
        "undecided",
        "record_error",
    )
    assert "Git cannot tell whether it is tracked" in report["why"]


def _key_like_run(monkeypatch, capsys, tmp_path, total, selected):
    """Run `selected` of `total` custom tests whose names all read as keys."""
    monkeypatch.chdir(tmp_path)
    names = [f"sk-mail{number:02}" for number in range(total)]
    config = _config(
        tmp_path,
        {
            "prompts": [{"name": name, "prompt": f"Reply {name}."} for name in names],
            "models": [MOCK_MODEL],
        },
    )
    tests = ",".join(selected(names))
    _run(monkeypatch, capsys, config, "--tests", tests, "--output-dir", "saved")
    (result,) = (tmp_path / "saved").glob("*.json")
    built = []
    canonical = attestation.canonical_test_selector

    def bounded(selector):
        built.append(selector)
        assert len(built) <= 20_000, "the search is not bounded"
        return canonical(selector)

    monkeypatch.setattr(attestation, "canonical_test_selector", bounded)
    return _run(monkeypatch, capsys, "attest", result, "--config", config)


def test_attest_finds_many_selected_tests_stored_redacted(
    monkeypatch, capsys, tmp_path
):
    code, _, err = _key_like_run(monkeypatch, capsys, tmp_path, 10, lambda names: names)

    assert code == 0, err


def test_attest_refuses_when_too_many_names_stored_redacted_could_have_run(
    monkeypatch, capsys, tmp_path
):
    # 12870 ways to pick 8 of 16, and the one that ran is tried last.
    code, _, err = _key_like_run(
        monkeypatch, capsys, tmp_path, 16, lambda names: names[8:]
    )

    assert code == 2
    assert "too many" in err


def _locked(folder, mode):
    folder.chmod(mode)
    if os.access(folder, os.R_OK | os.X_OK):
        folder.chmod(0o700)
        pytest.skip("directory permissions do not block reads here, as for root")


@pytest.mark.parametrize(
    ("given", "mode"),
    [("results", 0), ("results/b", 0), ("results", 0o444)],
    ids=["subfolder", "given-folder", "list-only"],
)
def test_gate_cannot_decide_when_a_records_folder_cannot_be_listed(
    monkeypatch, capsys, tmp_path, given, mode
):
    record = _attest(monkeypatch, capsys, tmp_path)
    for folder in ("results/a", "results/b"):
        (tmp_path / folder).mkdir()
    record.rename(tmp_path / "results/a/run.preflight.json")
    (tmp_path / "results/b/newer.preflight.json").write_text("{}")
    locked = tmp_path / "results/b"
    _locked(locked, mode)
    try:
        code, report = _gate(monkeypatch, capsys, "--records", given)
    finally:
        locked.chmod(0o700)

    assert (code, report["decision"], report["reason_code"]) == (
        3,
        "undecided",
        "record_error",
    )
    assert "results/b" in report["why"]


@pytest.mark.parametrize("target", ["missing", "loop.preflight.json"])
def test_gate_cannot_decide_on_a_dangling_record_link(
    monkeypatch, capsys, tmp_path, target
):
    _attest(monkeypatch, capsys, tmp_path)
    (tmp_path / "results/loop.preflight.json").symlink_to(target)

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (3, "record_error")
    assert "results/loop.preflight.json cannot be checked" in report["why"]


def test_gate_blocks_a_tests_record_made_before_the_inherited_rule(
    monkeypatch, capsys, tmp_path
):
    class Client:
        model = {"base_url": "https://example.test/v1"}  # noqa: RUF012

        def run(self, prompt, options):
            return {
                "ok": True,
                "latency_seconds": 1,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": 4,
                "response": "beta",
                "error": None,
                "observed_model": OBSERVED,
            }

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "create_client", lambda model, timeout: Client())
    model = {
        "provider": "openai_compatible",
        "model": "m",
        "base_url": "https://example.test/v1",
        "input_cost_per_million": 1,
        "output_cost_per_million": 1,
    }
    _config(
        tmp_path,
        {
            "validation": {"exact": "alpha"},
            "prompts": [{"name": "p", "prompt": "Answer."}],
            "models": [model],
        },
    )
    current = settings.custom_prompt_profile
    with monkeypatch.context() as earlier:
        # Earlier versions built the profile from the prompt alone.
        earlier.setattr(
            settings, "custom_prompt_profile", lambda prompt, *_: current(prompt)
        )
        for variable, value in GITHUB.items():
            earlier.setenv(variable, value)
        code, _, err = _run(
            earlier, capsys, "benchmark.json", "--tests", "p", "--no-env-file"
        )
        assert code == 0, err
        (result,) = (tmp_path / "results").glob("*.json")
        code, _, err = _run(earlier, capsys, "attest", result)
        assert code == 0, err

    code, report = _gate(monkeypatch, capsys, "--records", "results", "--tests", "p")

    assert (code, report["reason_code"]) == (1, "contract_changed")


@pytest.mark.parametrize(
    ("counts", "reason_code"),
    [
        ({"repetitions": 1, "suite_repetitions": 1}, "contract_changed"),
        ({}, "selection_changed"),
    ],
    ids=["equal-counts", "default-counts"],
)
def test_gate_blocks_a_prompt_record_whose_run_sent_the_profiles(
    monkeypatch, capsys, tmp_path, counts, reason_code
):
    class Client:
        model = {"base_url": "https://example.test/v1"}  # noqa: RUF012

        def run(self, prompt, options):
            return {
                "ok": True,
                "latency_seconds": 1,
                "input_tokens": 10,
                "output_tokens": 2,
                "response_chars": 4,
                "response": "beta",
                "error": None,
                "observed_model": OBSERVED,
            }

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "create_client", lambda model, timeout: Client())
    config = {
        **counts,
        "validation": {"exact": "beta"},
        "profiles": ["b"],
        "prompts": [
            {"name": "a", "prompt": "A."},
            {"name": "b", "prompt": "B."},
        ],
        "models": [
            {
                "provider": "openai_compatible",
                "model": "m",
                "base_url": "https://example.test/v1",
                "input_cost_per_million": 1,
                "output_cost_per_million": 1,
            }
        ],
    }
    _config(tmp_path, config)

    def record(patch, output):
        for variable, value in GITHUB.items():
            patch.setenv(variable, value)
        arguments = ("benchmark.json", "--prompt", "a", "--output-dir", output)
        code, _, err = _run(patch, capsys, *arguments, "--no-env-file")
        assert code == 0, err
        (result,) = (tmp_path / output).glob("*.json")
        code, _, err = _run(patch, capsys, "attest", result)
        assert code == 0, err

    current = settings.select_custom_prompt
    with monkeypatch.context() as earlier:
        # Earlier versions kept `profiles`, so the run sent them instead.
        def keep_profiles(loaded, name):
            return {**current(loaded, name), "profiles": loaded["profiles"]}

        earlier.setattr(run_command, "select_custom_prompt", keep_profiles)
        record(earlier, "old")
    code, report = _gate(monkeypatch, capsys, "--records", "old", "--prompt", "a")
    assert (code, report["reason_code"]) == (1, reason_code)

    with monkeypatch.context() as ci:
        record(ci, "new")
    code, report = _gate(monkeypatch, capsys, "--records", "new", "--prompt", "a")
    assert (code, report["reason_code"]) == (0, "fresh_pass")


def test_discovered_routes_decide_how_a_profile_request_is_built(tmp_path):
    base = {
        "prompt": "hi",
        "request": {
            "temperature": 0,
            "max_output_tokens": 128,
            "provider_options": {"mistral": {"top_p": 1}},
        },
    }
    route = {"provider": "mistral", "model": "mistral-large-4"}
    selection = {"tests": "agent-smoke"}
    listed = attestation.current_fingerprints(
        _config(tmp_path, {**base, "models": [route]}), selection
    )

    found = attestation.current_fingerprints(
        _config(tmp_path, {**base, "discovery": [{"provider": "mistral"}]}),
        selection,
        discovered=[route],
    )

    assert found["prompts"] == listed["prompts"]


def test_attest_accepts_a_discovery_config_whose_listed_models_all_ran(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    config = _config(tmp_path)
    _result(tmp_path, config)
    config.write_text(json.dumps({**CONFIG, "discovery": [{"provider": "openai"}]}))

    code, _, err = _run(
        monkeypatch, capsys, "attest", "results/run.json", "--config", config
    )

    assert code == 0, err


def _attest_edited(monkeypatch, capsys, tmp_path, *, profiled, summary, **model):
    """Attest a saved pass after editing its model's summary."""
    monkeypatch.chdir(tmp_path)
    path = _result(tmp_path, _config(tmp_path))
    result = json.loads(path.read_text())
    entry = result["models"][0]
    entry["summary"].update(summary)
    entry.update(model)
    if profiled:
        entry["profiles"] = [{"name": "p", "summary": entry.pop("summary")}]
    path.write_text(json.dumps(result))
    code, _, err = _run(monkeypatch, capsys, "attest", path)
    assert path.with_name("run.preflight.json").exists() == (code == 0)
    return code, err


@pytest.mark.parametrize("profiled", [False, True])
def test_attest_refuses_a_null_valid_output_rate(
    monkeypatch, capsys, tmp_path, profiled
):
    code, err = _attest_edited(
        monkeypatch,
        capsys,
        tmp_path,
        profiled=profiled,
        summary={"valid_output_rate": None},
    )

    assert code == 2
    assert "saved result valid_output_rate must be between 0 and 1" in err


@pytest.mark.parametrize("profiled", [False, True])
def test_attest_refuses_null_samples(monkeypatch, capsys, tmp_path, profiled):
    code, err = _attest_edited(
        monkeypatch, capsys, tmp_path, profiled=profiled, summary={}, samples=None
    )

    assert code == 2
    assert "result models are malformed" in err


@pytest.mark.parametrize("summary", [{"valid_output_rate": 0.5}, {"requests": 0}])
def test_attest_refuses_a_saved_pass_with_a_failed_test(
    monkeypatch, capsys, tmp_path, summary
):
    code, err = _attest_edited(
        monkeypatch, capsys, tmp_path, profiled=False, summary=summary
    )

    assert code == 2
    assert "a PASSED record cannot list failed or warned tests" in err


@pytest.mark.parametrize("kind", ["quick", "replay"])
def test_attest_says_a_replay_or_quick_result_cannot_be_attested(
    monkeypatch, capsys, tmp_path, kind
):
    monkeypatch.chdir(tmp_path)
    if kind == "quick":
        _run(monkeypatch, capsys, "--quick", "hi", "--models", "mock:m")
    else:
        config = {"prompt": "hi", "models": [{"provider": "mock", "model": "m"}]}
        _run(monkeypatch, capsys, _config(tmp_path, config))
        (first,) = (tmp_path / "results").glob("*.json")
        _run(monkeypatch, capsys, "--replay", first.rename(tmp_path / "first.json"))
    (saved,) = (tmp_path / "results").glob("*.json")

    code, _, err = _run(monkeypatch, capsys, "attest", saved)

    assert code == 2
    assert "cannot be attested" in err
    assert "--config" not in err.replace("as after --replay or --quick", "")


def test_attest_still_takes_a_quick_result_with_an_equal_config(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    _run(monkeypatch, capsys, "--quick", "hi", "--models", "mock:m")
    (saved,) = (tmp_path / "results").glob("*.json")
    config = {
        "name": "quick",
        "prompt": "hi",
        "models": [{"provider": "mock", "model": "m"}],
        "repetitions": 1,
        "warmups": 0,
    }

    code, _, err = _run(
        monkeypatch, capsys, "attest", saved, "--config", _config(tmp_path, config)
    )

    assert code == 0, err


def _newer_failure_elsewhere(monkeypatch, capsys, tmp_path):
    """An older pass in results/, and a newer failure in shared/run-2/."""
    _attest(monkeypatch, capsys, tmp_path, timestamp="2026-10-05T08:00:00+00:00")
    failed = _attest(monkeypatch, capsys, tmp_path, state="fail", name="new.json")
    (tmp_path / "shared/run-2").mkdir(parents=True)
    failed.rename(tmp_path / "shared/run-2/failed.preflight.json")


def test_gate_cannot_decide_on_a_linked_folder_outside_the_records(
    monkeypatch, capsys, tmp_path
):
    _newer_failure_elsewhere(monkeypatch, capsys, tmp_path)
    (tmp_path / "results/latest").symlink_to(tmp_path / "shared/run-2")

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["decision"], report["reason_code"]) == (
        3,
        "undecided",
        "record_error",
    )
    assert report["why"].startswith(
        "results/latest cannot be checked: it is a link the gate does not follow."
    )
    assert report["next"] == [
        (
            "if results/latest leads to a folder of records, give that folder to "
            "--records too; otherwise remove the link"
        )
    ]
    assert "shared" not in json.dumps(report)


def test_gate_reads_a_linked_folder_given_to_records(monkeypatch, capsys, tmp_path):
    _newer_failure_elsewhere(monkeypatch, capsys, tmp_path)
    (tmp_path / "results/latest").symlink_to(tmp_path / "shared/run-2")

    code, report = _gate(monkeypatch, capsys, "--records", "results", "results/latest")

    assert (code, report["reason_code"]) == (1, "failed_record")


def test_gate_passes_over_a_link_into_the_records(monkeypatch, capsys, tmp_path):
    record = _attest(monkeypatch, capsys, tmp_path)
    (tmp_path / "results/run-1").mkdir()
    record.rename(tmp_path / "results/run-1/run.preflight.json")
    (tmp_path / "results/latest").symlink_to("run-1")
    (tmp_path / "results/run-1/top").symlink_to("..")

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (0, "fresh_pass")
    assert [item["path"] for item in report["records"]] == [
        "results/run-1/run.preflight.json"
    ]


@pytest.mark.parametrize(
    ("name", "target"),
    [
        ("up", ".."),
        ("gone", "../shared/missing"),
        ("x.preflight.json", "../shared/run-2"),
        ("sibling", "../results2"),
    ],
    ids=["parent", "broken", "record-suffix", "same-prefix"],
)
def test_gate_cannot_decide_on_other_links_out_of_the_records(
    monkeypatch, capsys, tmp_path, name, target
):
    _attest(monkeypatch, capsys, tmp_path)
    (tmp_path / "shared/run-2").mkdir(parents=True)
    (tmp_path / "results2").mkdir()
    (tmp_path / "results" / name).symlink_to(target)

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (3, "record_error")
    assert f"results/{name} cannot be checked: it is a link" in report["why"]


def test_gate_cannot_decide_on_a_link_to_a_target_it_may_not_reach(
    monkeypatch, capsys, tmp_path
):
    _newer_failure_elsewhere(monkeypatch, capsys, tmp_path)
    (tmp_path / "results/latest").symlink_to(tmp_path / "shared/run-2")
    locked = tmp_path / "shared"
    _locked(locked, 0)
    try:
        code, report = _gate(monkeypatch, capsys, "--records", "results")
    finally:
        locked.chmod(0o700)

    assert (code, report["reason_code"]) == (3, "record_error")
    assert "results/latest cannot be checked" in report["why"]


@pytest.mark.parametrize("given", ["results", "results/closed", "alias"])
@pytest.mark.parametrize("entry", ["plain-file", "inside-link"])
def test_gate_cannot_decide_on_any_entry_in_a_folder_it_cannot_enter(
    monkeypatch, capsys, tmp_path, entry, given
):
    _attest(monkeypatch, capsys, tmp_path)
    locked = tmp_path / "results/closed"
    locked.mkdir()
    for name in ("one", "two"):
        if entry == "plain-file":
            (locked / name).write_text("notes")
        else:
            (locked / name).symlink_to("..")
    (tmp_path / "alias").symlink_to(locked)
    _locked(locked, 0o444)
    try:
        code, report = _gate(
            monkeypatch, capsys, "--records", *dict.fromkeys(["results", given])
        )
    finally:
        locked.chmod(0o700)

    assert (code, report["reason_code"]) == (3, "record_error")
    assert [
        (item["path"], item["reason"])
        for item in report["records"]
        if item["verdict"] == "record_error"
    ] == [("results/closed", "it can be listed but not entered")]


def test_gate_cannot_decide_on_a_link_in_a_folder_it_cannot_enter(
    monkeypatch, capsys, tmp_path
):
    _newer_failure_elsewhere(monkeypatch, capsys, tmp_path)
    locked = tmp_path / "results/closed"
    locked.mkdir()
    (locked / "latest").symlink_to(tmp_path / "shared/run-2")
    _locked(locked, 0o444)
    try:
        code, report = _gate(monkeypatch, capsys, "--records", "results")
    finally:
        locked.chmod(0o700)

    assert (code, report["decision"], report["reason_code"]) == (
        3,
        "undecided",
        "record_error",
    )
    assert report["why"].startswith(
        "results/closed cannot be checked: it can be listed but not entered."
    )
    assert report["next"] == [
        (
            "allow the gate to enter results/closed, or move it out of the folders "
            "given to --records"
        )
    ]


def test_gate_passes_over_an_empty_folder_it_cannot_enter(
    monkeypatch, capsys, tmp_path
):
    _attest(monkeypatch, capsys, tmp_path)
    locked = tmp_path / "results/closed"
    locked.mkdir()
    _locked(locked, 0o444)
    try:
        code, report = _gate(monkeypatch, capsys, "--records", "results")
    finally:
        locked.chmod(0o700)

    assert (code, report["reason_code"]) == (0, "fresh_pass")


@pytest.mark.parametrize(
    "given",
    [("results", "results/sub"), ("results/sub", "results")],
    ids=["outer-first", "inner-first"],
)
def test_gate_names_each_problem_once_when_records_folders_overlap(
    monkeypatch, capsys, tmp_path, given
):
    _attest(monkeypatch, capsys, tmp_path)
    sub = tmp_path / "results/sub"
    (sub / "closed").mkdir(parents=True)
    (tmp_path / "shared").mkdir()
    (sub / "latest").symlink_to(tmp_path / "shared")
    (sub / "gone.preflight.json").symlink_to("missing")
    (tmp_path / "current").symlink_to(sub / "closed")
    _locked(sub / "closed", 0)
    try:
        code, report = _gate(monkeypatch, capsys, "--records", *given, "current")
    finally:
        (sub / "closed").chmod(0o700)

    assert (code, report["reason_code"]) == (3, "record_error")
    assert sorted(
        item["path"] for item in report["records"] if item["verdict"] == "record_error"
    ) == [
        "results/sub/closed",
        "results/sub/gone.preflight.json",
        "results/sub/latest",
    ]


def test_gate_cannot_decide_on_a_link_to_a_file_it_may_not_reach(
    monkeypatch, capsys, tmp_path
):
    _attest(monkeypatch, capsys, tmp_path)
    locked = tmp_path / "shared"
    locked.mkdir()
    (locked / "notes.txt").write_text("notes")
    (tmp_path / "results/notes.txt").symlink_to(locked / "notes.txt")
    _locked(locked, 0)
    try:
        code, report = _gate(monkeypatch, capsys, "--records", "results")
    finally:
        locked.chmod(0o700)

    assert (code, report["reason_code"]) == (3, "record_error")
    assert "results/notes.txt cannot be checked" in report["why"]


def test_gate_asks_about_each_other_entry_of_a_records_folder_once(
    monkeypatch, capsys, tmp_path
):
    _attest(monkeypatch, capsys, tmp_path)
    names = [f"notes-{number}.txt" for number in range(50)]
    for name in names:
        (tmp_path / "results" / name).write_text("notes")
    asked = []
    lstat = os.lstat

    def counted(path, *args, **kwargs):
        asked.append(os.path.basename(path))
        return lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", counted)

    code, _ = _gate(monkeypatch, capsys, "--records", "results")

    assert code == 0
    assert sorted(name for name in asked if name in names) == sorted(names)


def test_gate_ignores_a_link_to_a_file_that_is_not_a_record(
    monkeypatch, capsys, tmp_path
):
    _attest(monkeypatch, capsys, tmp_path)
    (tmp_path / "notes.txt").write_text("notes")
    (tmp_path / "results/notes.txt").symlink_to(tmp_path / "notes.txt")

    code, report = _gate(monkeypatch, capsys, "--records", "results")

    assert (code, report["reason_code"]) == (0, "fresh_pass")


def test_gate_next_command_accepts_a_name_starting_with_a_hyphen(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    _config(
        tmp_path,
        {
            "prompts": [{"name": "-short", "prompt": "Reply OK."}],
            "models": [{"provider": "openai", "model": "gpt-4.1-mini"}],
        },
    )

    (tmp_path / "results").mkdir()
    arguments = ["benchmark.json", "--prompt=-short", "--records", "results"]

    _, report = _gate(monkeypatch, capsys, *arguments)
    command = shlex.split(report["next"][0].split("   (")[0])

    code, out, err = _run(monkeypatch, capsys, *command[1:])
    assert code == 0, err
    assert out


# price source per route


def _priced_record(monkeypatch, capsys, tmp_path, ledger):
    """Attest a result that used `ledger`; return the record path."""
    monkeypatch.chdir(tmp_path)
    result = _result(tmp_path, _config(tmp_path))
    saved = json.loads(result.read_text())
    saved["pricing_ledger"] = ledger
    result.write_text(json.dumps(saved))
    code, _, err = _run(monkeypatch, capsys, "attest", "results/run.json")
    assert code == 0, err
    return tmp_path / "results/run.preflight.json"


def _ledger(*models, **policy):
    return resolve_pricing(list(models), {"today": TODAY, **policy})["ledger"]


def _price_sources(record):
    routes = _descriptor(json.loads(record.read_text()), "routes")["annotations"]
    return [(route["model"], route["priceSource"]) for route in routes["routes"]]


def _review_dates(record):
    routes = _descriptor(json.loads(record.read_text()), "routes")["annotations"]
    return [route["pricingAsOf"] for route in routes["routes"]]


def _owner_priced(model, provider="openai", **metadata):
    priced = {
        "provider": provider,
        "model": model,
        "input_cost_per_million": 1.0,
        "output_cost_per_million": 2.0,
    }
    if metadata:
        priced["pricing_metadata"] = metadata
    return priced


def test_attest_names_the_price_source_of_each_route(monkeypatch, capsys, tmp_path):
    data = tmp_path / "models.json"
    row = {
        "input_cost_per_million": 1.0,
        "output_cost_per_million": 2.0,
        "as_of": "2026-10-16",
        "source_url": "https://example.com/pricing",
    }
    data.write_text(
        json.dumps({"schema_version": 1, "prices": {"openai": {"gpt-overlay": row}}})
    )
    with model_data.applied(model_data.load_overlay(data, "models.json")):
        overlay = _ledger({"provider": "openai", "model": "gpt-overlay"})
    listed = {"provider": "openrouter", "model": "acme/listed"}
    price = {"input_cost_per_million": 1.0, "output_cost_per_million": 2.0}
    ledger = [
        *_ledger({"provider": "openai", "model": "gpt-4.1-mini"}),
        *overlay,
        *_ledger(_owner_priced("gpt-own")),
        *_ledger(listed, catalog=[{**listed, **price}]),
        *_ledger({"provider": "openai", "model": "gpt-unpriced"}),
    ]

    record = _priced_record(monkeypatch, capsys, tmp_path, ledger)

    assert _price_sources(record) == [
        ("gpt-4.1-mini", "bundled"),
        ("gpt-overlay", "overlay"),
        ("gpt-own", "owner"),
        ("acme/listed", "catalog"),
        ("gpt-unpriced", None),
    ]
    _, report, _ = _run(monkeypatch, capsys, "verify", record, "--json")
    assert [route["price_source"] for route in json.loads(report)["routes"]] == [
        "bundled",
        "overlay",
        "owner",
        "catalog",
        None,
    ]


def test_attest_records_the_review_date_of_each_price(monkeypatch, capsys, tmp_path):
    data = tmp_path / "models.json"
    row = {
        "input_cost_per_million": 1.0,
        "output_cost_per_million": 2.0,
        "as_of": "2026-10-15",
        "source_url": "https://example.com/pricing",
    }
    data.write_text(
        json.dumps({"schema_version": 1, "prices": {"openai": {"gpt-overlay": row}}})
    )
    with model_data.applied(model_data.load_overlay(data, "models.json")):
        overlay = _ledger({"provider": "openai", "model": "gpt-overlay"})
    bundled = _ledger({"provider": "openai", "model": "gpt-4.1-mini"})
    ledger = [
        *bundled,
        *overlay,
        *_ledger(_owner_priced("gpt-own", as_of="2026-10-14")),
    ]

    record = _priced_record(monkeypatch, capsys, tmp_path, ledger)

    assert _review_dates(record) == [bundled[0]["as_of"], "2026-10-15", "2026-10-14"]


@pytest.mark.parametrize(
    "as_of",
    [
        "ACME ref 7781",
        "20261016",
        "2026-W42-5",
        "2026-02-30",
        "2026-10-16T00:00:00",
        "2026-10-16\n",
        "\uff12\uff10\uff12\uff16-10-16",
        "",
        None,
        7,
        ["ACME"],
    ],
)
def test_attest_records_no_review_date_for_text_that_is_not_a_date(
    monkeypatch, capsys, tmp_path, as_of
):
    ledger = _ledger(_owner_priced("gpt-own"))
    ledger[0]["as_of"] = as_of

    record = _priced_record(monkeypatch, capsys, tmp_path, ledger)

    assert _review_dates(record) == [None]
    assert "ACME" not in record.read_text()
    saved = json.loads((tmp_path / "results/run.json").read_text())
    data = json.loads(record.read_text())
    for name in ("contract", "routes", "pricing"):
        assert _descriptor(data, name)["digest"] == {
            "sha256": saved["provenance"][f"{name}_sha256"]
        }
    evidence = _descriptor(data, "evidence")
    assert evidence["digest"] == {
        "sha256": evidence["annotations"]["provenance"]["evidence_sha256"]
    }


def test_verify_and_gate_accept_a_record_with_an_old_review_date_text(
    monkeypatch, capsys, tmp_path
):
    record = _attest(monkeypatch, capsys, tmp_path)
    code, out, _ = _run(monkeypatch, capsys, "verify", record, "--json")
    gate_code, gate = _gate(monkeypatch, capsys, "--records", "results")

    def edit(data):
        route = _descriptor(data, "routes")["annotations"]["routes"][0]
        route["pricingAsOf"] = "ACME ref 7781"

    _edit_record(record, edit)
    old_code, old_out, _ = _run(monkeypatch, capsys, "verify", record, "--json")
    old_gate_code, old_gate = _gate(monkeypatch, capsys, "--records", "results")

    assert (old_code, json.loads(old_out)) == (code, json.loads(out))
    assert (old_gate_code, old_gate["reason_code"]) == (gate_code, gate["reason_code"])
    assert (gate_code, gate["reason_code"]) == (0, "fresh_pass")


@pytest.mark.parametrize("source", ["contract with ACME, ref 7781", 7, ["a"]])
def test_attest_never_copies_an_owner_written_price_source(
    monkeypatch, capsys, tmp_path, source
):
    ledger = _ledger(_owner_priced("gpt-own", source=source))

    record = _priced_record(monkeypatch, capsys, tmp_path, ledger)

    assert _price_sources(record) == [("gpt-own", "owner")]
    assert "ACME" not in record.read_text()


def test_attest_does_not_call_an_unlisted_price_bundled(monkeypatch, capsys, tmp_path):
    ledger = _ledger(_owner_priced("gpt-own", source="official snapshot"))
    assert ledger[0]["source"] == "official snapshot"

    record = _priced_record(monkeypatch, capsys, tmp_path, ledger)

    assert _price_sources(record) == [("gpt-own", None)]


@pytest.mark.parametrize("metadata", [None, {"as_of": "2026-10-16"}])
def test_attest_reads_a_tiers_only_price_as_owner(
    monkeypatch, capsys, tmp_path, metadata
):
    model = {
        "provider": "openai",
        "model": "gpt-tiered",
        "pricing_tiers": [
            {"input_cost_per_million": 1.0, "output_cost_per_million": 2.0}
        ],
    }
    if metadata:
        model["pricing_metadata"] = metadata

    record = _priced_record(monkeypatch, capsys, tmp_path, _ledger(model))

    assert _price_sources(record) == [("gpt-tiered", "owner")]


def test_attest_names_a_mixed_case_foundry_price_as_bundled(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.setitem(
        pricing.PUBLIC_PRICING, ("foundry", "gpt-x"), (1.0, 2.0, "2026-10-16")
    )
    entry = _ledger(_owner_priced("GPT-X", provider="foundry"))[0]
    entry["source"] = "official snapshot"

    record = _priced_record(monkeypatch, capsys, tmp_path, [entry])

    assert _price_sources(record) == [("GPT-X", "bundled")]


def test_attest_pairs_price_sources_with_repeated_routes(monkeypatch, capsys, tmp_path):
    ledger = [
        *_ledger({"provider": "openai", "model": "gpt-4.1-mini"}),
        *_ledger(_owner_priced("gpt-4.1-mini", source="my sheet")),
    ]

    record = _priced_record(monkeypatch, capsys, tmp_path, ledger)

    assert _price_sources(record) == [
        ("gpt-4.1-mini", "bundled"),
        ("gpt-4.1-mini", "owner"),
    ]


@pytest.mark.parametrize(
    ("provider", "model", "rate"),
    [
        ("openai", "gpt-5.5", "cache_write_input_cost_per_million"),
        ("cohere", "command-r-plus-08-2024", "cached_input_cost_per_million"),
    ],
)
def test_attest_price_source_does_not_show_an_owner_cache_rate(
    monkeypatch, capsys, tmp_path, provider, model, rate
):
    ledger = _ledger({"provider": provider, "model": model, rate: 0.0})
    assert ledger[0][rate] == 0.0

    record = _priced_record(monkeypatch, capsys, tmp_path, ledger)

    assert _price_sources(record) == [(model, "bundled")]


@pytest.mark.parametrize(
    ("label", "shown"),
    [
        ("live catalog", "catalog"),
        ("openrouter routed", "catalog"),
        ("models overlay", "bundled"),
    ],
)
def test_attest_price_source_of_a_config_label_on_a_bundled_model(
    monkeypatch, capsys, tmp_path, label, shown
):
    ledger = _ledger(_owner_priced("gpt-4.1-mini", source=label))

    record = _priced_record(monkeypatch, capsys, tmp_path, ledger)

    assert _price_sources(record) == [("gpt-4.1-mini", shown)]


@pytest.mark.parametrize("label", ["live catalog", "openrouter routed"])
def test_attest_reads_tiers_beside_a_catalog_price_as_owner(
    monkeypatch, capsys, tmp_path, label
):
    # Tiers apply before the catalog rates; calls above a last limit pay those.
    free = {"input_cost_per_million": 0.0, "output_cost_per_million": 0.0}
    model = {
        "provider": "openrouter",
        "model": "acme/tiered",
        "pricing_tiers": [free],
        "input_cost_per_million": 5.0,
        "output_cost_per_million": 20.0,
        "pricing_metadata": {"source": label, "as_of": TODAY.isoformat()},
    }

    record = _priced_record(monkeypatch, capsys, tmp_path, _ledger(model))

    assert _price_sources(record) == [("acme/tiered", "owner")]


def _set_price_source(path, value):
    def edit(record):
        route = _descriptor(record, "routes")["annotations"]["routes"][0]
        if value is UNRECORDED:
            del route["priceSource"]
        else:
            route["priceSource"] = value

    _edit_record(path, edit)


@pytest.mark.parametrize(
    "value",
    [UNRECORDED, "list price", 7, ["bundled"]],
    ids=["absent", "unknown-word", "number", "list"],
)
def test_verify_and_gate_show_no_price_source_for_an_absent_or_unknown_one(
    monkeypatch, capsys, tmp_path, value
):
    record = _attest(monkeypatch, capsys, tmp_path)
    _set_price_source(record, value)

    code, out, _ = _run(monkeypatch, capsys, "verify", record, "--json")
    gate_code, gate = _gate(monkeypatch, capsys, "--records", "results")

    report = json.loads(out)
    assert (code, report["integrity"]["ok"]) == (0, True)
    assert report["routes"][0]["price_source"] is None
    assert (gate_code, gate["reason_code"]) == (0, "fresh_pass")
    assert gate["records"][0]["routes"][0]["price_source"] is None


def test_attest_reads_catalog_tiers_as_catalog(monkeypatch, capsys, tmp_path):
    rates = {"input_cost_per_million": 5.0, "output_cost_per_million": 20.0}
    model = {
        "provider": "openrouter",
        "model": "acme/long",
        "pricing_tiers": [{"up_to_input_tokens": 100, **rates}, dict(rates)],
        **rates,
        "pricing_metadata": {
            "source": "openrouter routed",
            "as_of": TODAY.isoformat(),
            "prompt_sizes": "all",
        },
    }

    record = _priced_record(monkeypatch, capsys, tmp_path, _ledger(model))

    assert _price_sources(record) == [("acme/long", "catalog")]


class _AnsweringClient:
    model = {"base_url": "https://example.test/v1"}  # noqa: RUF012

    def run(self, prompt, options):
        return {
            "ok": True,
            "latency_seconds": 1,
            "input_tokens": 10,
            "output_tokens": 2,
            "response_chars": 2,
            "response": "{}",
            "error": None,
            "observed_model": OBSERVED,
        }


@pytest.mark.parametrize(
    ("repetitions", "selection", "digest"),
    [
        (
            5,
            None,
            "22c6e172ac55da4645d50da7ab92d24d094e277b4796370fc35c08ed1e8828b7",  # pragma: allowlist secret
        ),
        (
            1,
            {"tests": "a,b", "environment": "ci", "smoke": True},
            "3aeef5637f1c402b25848a0cb2b4eada8102ffe520506e6630c87ec482c50435",  # pragma: allowlist secret
        ),
    ],
    ids=["no-flags", "tests-environment-smoke"],
)
def test_selection_digest_is_pinned(
    monkeypatch, tmp_path, repetitions, selection, digest
):
    monkeypatch.setattr(
        runner, "create_client", lambda model, timeout: _AnsweringClient()
    )
    config = load_config(_config(tmp_path, {**CONFIG, "repetitions": repetitions}))

    result = runner.run_benchmark(config, selection=selection)

    assert result["selection_sha256"] == digest


# Key-like names are stored redacted; the others are not ASCII.
NAMED_CONFIG = {
    "validation": {"json_object": True},
    "prompts": [{"name": "sk-SK", "prompt": "Answer in žltá."}],
    "models": [{"provider": "openai", "model": "gpt-4.1-mini"}],
    "environments": {"sk-žltá": {"repetitions": 1}},
}


@pytest.mark.parametrize(
    "flags",
    [
        ("--env", "sk-žltá", "--smoke", "--prompt", "sk-SK"),
        ("--env", "sk-žltá", "--smoke", "--tests", "sk-SK"),
        ("--env", "sk-žltá", "--smoke", "--migration-check"),
    ],
    ids=["prompt", "tests", "migration-check"],
)
def test_attest_records_the_selection_the_run_hashed(
    monkeypatch, capsys, tmp_path, flags
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        runner, "create_client", lambda model, timeout: _AnsweringClient()
    )
    config = _config(tmp_path, NAMED_CONFIG)
    _run(monkeypatch, capsys, config, *flags, "--output-dir", "saved")
    (path,) = (tmp_path / "saved").glob("*.json")
    result = json.loads(path.read_text())

    code, _, err = _run(monkeypatch, capsys, "attest", path, "--config", config)

    assert code == 0, err
    (record,) = (tmp_path / "saved").glob("*.preflight.json")
    evidence = _evidence(json.loads(record.read_text()))
    stored = result["selection"]
    assert evidence["selectionSha256"] == result["selection_sha256"]
    assert list(evidence["selection"].items()) == [
        ("prompt", stored["prompt"]),
        ("tests", stored["tests"]),
        ("environment", stored["environment"]),
        ("migrationCheck", stored["migration_check"]),
        ("smoke", True),
        ("repetitions", 1),
    ]
    assert "sk-žltá" not in record.read_text()


def test_attest_refuses_a_result_whose_selection_is_not_an_object(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    path = _result(tmp_path, _config(tmp_path))
    path.write_text(json.dumps({**json.loads(path.read_text()), "selection": "json"}))

    code, _, err = _run(monkeypatch, capsys, "attest", path)

    assert code == 2
    assert "carries a malformed selection" in err
    assert not list(path.parent.glob("*.preflight.json"))


@pytest.mark.parametrize(
    ("count", "text"), [(0, "0 repetitions"), (1, "1 repetition"), (2, "2 repetitions")]
)
def test_selection_depth_counts_repetitions(count, text):
    selection = {"repetitions": count}
    assert (
        gate_explanations.selection_with_depth(selection)
        == f"a default run ({text} per prompt)"
    )


@pytest.mark.parametrize(
    ("count", "text"),
    [(0, "0 blocking warnings"), (1, "1 blocking warning"), (2, "2 blocking warnings")],
)
def test_inconclusive_record_counts_blocking_warnings(count, text):
    newest = {"blocking_warnings": count, "path": "run.preflight.json"}
    why, _ = gate_explanations.explain_inconclusive_record(newest, None)
    assert f"the run was inconclusive with {text}, and" in why


@pytest.mark.parametrize(
    ("days", "text"),
    [(0, "checked today"), (1, "1 day old"), (2, "2 days old")],
)
def test_record_age_counts_days(days, text):
    assert gate_explanations.describe_age(days) == text


@pytest.mark.parametrize("output", [[], ["--json"]])
def test_gate_masks_key_like_paths_and_prompt_names(
    monkeypatch, tmp_path, capsys, output
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "results").mkdir()
    name = "sk-privateprompt"
    path = _config(
        tmp_path, {**KEY_LIKE_CONFIGS["--prompt"](name), "models": CONFIG["models"]}
    ).rename("sk-privatepath.json")
    code, out, err = _run(
        monkeypatch,
        capsys,
        "gate",
        path.name,
        *REPO,
        "--records",
        "results",
        "--prompt",
        name,
        *output,
    )
    assert code == 1, (out, err)
    assert name not in out
    assert path.name not in out
    assert "[REDACTED]" in out
    if output:
        report = json.loads(out)
        assert report["decision"] == "blocked"
        assert report["selection"]["prompt"] == "[REDACTED]"
        assert report["config"] == "[REDACTED]"
