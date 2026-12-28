"""`attest` without `--config`: the recorded config must still be what ran."""

import argparse
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from llm_preflight import attestation, cli, mcp, runner
from llm_preflight import config as settings
from llm_preflight.commands.migrate import migrate_smoke
from llm_preflight.contracts import value_fingerprint

CONFIG = {
    "name": "demo",
    "prompts": [{"name": "greet", "prompt_file": "greet.txt"}],
    "profiles": "greet",
    "validation": {"json_object": True},
    "models": [{"provider": "mock", "model": "local", "response": "{}"}],
    "repetitions": 1,
    "warmups": 0,
}
PLAIN = {
    "name": "plain",
    "prompt": "Reply with ok.",
    "validation": {"exact": "ok"},
    "models": [{"provider": "mock", "model": "local", "response": "ok"}],
    "repetitions": 1,
    "warmups": 0,
}


@pytest.fixture(autouse=True)
def local_run(monkeypatch, tmp_path):
    for name in (
        "REPOSITORY",
        "WORKFLOW",
        "RUN_ID",
        "RUN_ATTEMPT",
        "SHA",
        "SERVER_URL",
    ):
        monkeypatch.delenv(f"GITHUB_{name}", raising=False)
    monkeypatch.chdir(tmp_path)


def _png(width):
    header = b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR"
    return header + width.to_bytes(4, "big") + (1).to_bytes(4, "big") + bytes(9)


def _write(tmp_path, config):
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config))
    (tmp_path / "greet.txt").write_text("Say hello as JSON.")
    return path


def _cli(monkeypatch, capsys, *arguments):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *map(str, arguments)])
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    else:
        code = 0
    return code, capsys.readouterr().err


def _ran(monkeypatch, capsys, tmp_path, *flags):
    code, err = _cli(
        monkeypatch, capsys, "benchmark.json", "--output-dir", "results", *flags
    )
    assert code in {0, 1, 3}, err
    (result,) = (tmp_path / "results").glob("*.json")
    return result


def _attest(monkeypatch, capsys, result, *flags):
    return _cli(monkeypatch, capsys, "attest", result, "--force", *flags)


def _test_result_statement(predicate):
    """An in-toto test-result statement, which another tool can write too."""
    statement = {
        "_type": attestation.STATEMENT_TYPE,
        "predicateType": attestation.PREDICATE_TYPE,
        "predicate": predicate,
    }
    return json.dumps(statement).encode()


def _existing_record(path):
    """What `--force` may replace: a file marked as a preflight record."""
    evidence = {"configuration": [{"name": "llm-preflight/evidence"}]}
    path.write_bytes(_test_result_statement(evidence))


def _change(path, edit):
    data = json.loads(path.read_text())
    edit(data)
    path.write_text(json.dumps(data))


@pytest.mark.parametrize(
    ("edit", "differs"),
    [
        (lambda c: c.update(validation={"exact": "no"}), "contract"),
        (lambda c: c["models"][0].update(model="other"), "routes"),
        (lambda c: c.update(request={"temperature": 1}), "prompts"),
    ],
)
def test_attest_refuses_a_recorded_config_edited_since_the_run(
    monkeypatch, capsys, tmp_path, edit, differs
):
    path = _write(tmp_path, PLAIN)
    result = _ran(monkeypatch, capsys, tmp_path)
    _change(path, edit)

    code, err = _attest(monkeypatch, capsys, result)

    assert code == 2
    assert "the result did not run" in err and differs in err
    assert not result.with_suffix(".preflight.json").exists()


@pytest.mark.parametrize(
    ("changed", "flags"),
    [
        ("greet.txt", ()),
        ("top.png", ()),
        ("staging.png", ("--env", "staging")),
    ],
)
def test_attest_refuses_when_a_prompt_file_or_image_changed(
    monkeypatch, capsys, tmp_path, changed, flags
):
    def request(name):
        return {"input_images": [{"path": name, "mime_type": "image/png"}]}

    (tmp_path / "top.png").write_bytes(_png(1))
    (tmp_path / "staging.png").write_bytes(_png(2))
    _write(
        tmp_path,
        {
            **CONFIG,
            "request": request("top.png"),
            "environments": {"staging": {"request": request("staging.png")}},
        },
    )
    result = _ran(monkeypatch, capsys, tmp_path, *flags)
    assert _attest(monkeypatch, capsys, result)[0] == 0
    result.with_suffix(".preflight.json").unlink()
    (tmp_path / changed).write_bytes(
        _png(3) if changed.endswith(".png") else b"Say goodbye as JSON."
    )

    code, err = _attest(monkeypatch, capsys, result)

    assert code == 2 and "prompts differ" in err


def _as_another_version_fingerprinted(result):
    def edit(data):
        evidence = data["provenance"]
        evidence.pop("evidence_sha256")
        evidence["contract_sha256"] = "1" * 64
        evidence["routes_sha256"] = "2" * 64
        evidence["evidence_sha256"] = value_fingerprint(evidence)

    _change(result, edit)


def test_attest_accepts_an_unchanged_config_another_version_fingerprinted(
    monkeypatch, capsys, tmp_path
):
    _write(tmp_path, PLAIN)
    result = _ran(monkeypatch, capsys, tmp_path)
    _as_another_version_fingerprinted(result)

    assert _attest(monkeypatch, capsys, result)[0] == 0


def test_attest_accepts_an_unchanged_config_this_version_refuses(
    monkeypatch, capsys, tmp_path
):
    _write(tmp_path, PLAIN)
    result = _ran(monkeypatch, capsys, tmp_path)

    def refuse(config):
        raise ValueError("unknown setting 'name'")

    monkeypatch.setattr(settings, "validate_config_shape", refuse)

    assert _attest(monkeypatch, capsys, result)[0] == 0


def test_attest_accepts_a_reformatted_config(monkeypatch, capsys, tmp_path):
    path = _write(tmp_path, PLAIN)
    result = _ran(monkeypatch, capsys, tmp_path)
    _as_another_version_fingerprinted(result)
    reordered = dict(reversed(list(PLAIN.items())))
    path.write_text(json.dumps(reordered, indent=8))

    assert _attest(monkeypatch, capsys, result)[0] == 0


def test_attest_without_a_recorded_digest_is_not_compared(
    monkeypatch, capsys, tmp_path
):
    path = _write(tmp_path, PLAIN)
    result = _ran(monkeypatch, capsys, tmp_path)
    _change(result, lambda data: data.pop("source_config_sha256"))
    _change(path, lambda c: c.update(validation={"exact": "no"}))

    assert _attest(monkeypatch, capsys, result)[0] == 0


def test_source_digest_is_pinned(tmp_path):
    """Changing the formula would refuse unchanged configs across versions."""
    path = tmp_path / "benchmark.json"
    path.write_text(
        json.dumps(
            {
                "prompts": [
                    {"name": "a", "prompt_file": "a.txt"},
                    {"name": "b", "prompt_file": "../outside.txt"},
                    {"name": "c", "prompt_file": "missing.txt"},
                ],
                "api_key": "not-hashed",  # pragma: allowlist secret
            }
        )
    )
    (tmp_path / "a.txt").write_text("hello")

    assert (
        settings.source_digest(path)
        == (
            "3871b3206c0ac4214f7335854a1188249d3e42bdbf423131666e7038090a8b6a"  # pragma: allowlist secret
        )
    )


def test_source_digest_ignores_a_credential_written_in_the_config(tmp_path):
    path = tmp_path / "benchmark.json"
    path.write_text('{"api_key": "one"}')  # pragma: allowlist secret
    first = settings.source_digest(path)
    path.write_text('{"api_key": "two"}')  # pragma: allowlist secret

    assert settings.source_digest(path) == first


def test_run_migrate_and_mcp_results_record_the_source_digest(
    monkeypatch, capsys, tmp_path
):
    path = _write(tmp_path, PLAIN)
    expected = settings.source_digest(path)
    ran = json.loads(_ran(monkeypatch, capsys, tmp_path).read_text())

    migrated = migrate_smoke(
        path,
        argparse.Namespace(
            output_dir=tmp_path / "migrated", env_file=None, no_env_file=True
        ),
    )["result"]

    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "run_preflight", "arguments": {"config": "benchmark.json"}},
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call) + "\n"))
    capsys.readouterr()
    mcp.main(["--workspace", str(tmp_path)])
    served = json.loads(capsys.readouterr().out)["result"]["structuredContent"]

    for result in (ran, migrated, served):
        assert result["source_config_sha256"] == expected


def test_loading_a_config_records_no_source_digest(tmp_path):
    """Loaded configs can be written to disk, so loading must not add it."""
    path = _write(tmp_path, PLAIN)

    for loaded in (settings.load_config(path), settings.load_prepared_config(path)):
        assert not [key for key in loaded if key.startswith("_source")]


def test_attest_accepts_an_unchanged_config_run_with_some_models(
    monkeypatch, capsys, tmp_path
):
    other = {"provider": "mock", "model": "other", "response": "ok"}
    path = _write(tmp_path, {**PLAIN, "models": [*PLAIN["models"], other]})
    config = settings.prepare_config(settings.load_run_config(path))
    config["models"] = config["models"][:1]
    result = tmp_path / "some.json"
    result.write_text(json.dumps(runner.run_benchmark(config)))

    assert _attest(monkeypatch, capsys, result)[0] == 0
    code, err = _attest(monkeypatch, capsys, result, "--config", path)
    assert code == 2 and "routes differ" in err


@pytest.mark.parametrize("flags", [("--output-dir", "results"), ("--dry-run",)])
def test_a_config_that_can_be_read_once_still_runs(tmp_path, flags):
    text = json.dumps(PLAIN)
    path = tmp_path / "benchmark.json"
    path.write_text(text)

    ran = subprocess.run(
        [sys.executable, "-m", "llm_preflight", "/dev/stdin", *flags],
        input=text,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])},
        timeout=60,
        check=False,
    )

    assert ran.returncode in {0, 1, 3}, ran.stderr
    if "--output-dir" in flags:
        (result,) = (tmp_path / "results").glob("*.json")
        saved = json.loads(result.read_text())
        assert saved["source_config_sha256"] == settings.source_digest(path)


@pytest.mark.parametrize(("edited", "expected"), [(False, 0), (True, 2)])
def test_attest_follows_a_config_linked_into_another_folder(
    monkeypatch, capsys, tmp_path, edited, expected
):
    """The prompt file sits beside the link, the config's own file does not."""
    shared = tmp_path / "shared"
    shared.mkdir()
    target = _write(shared, CONFIG)
    (shared / "greet.txt").unlink()
    (tmp_path / "greet.txt").write_text("Say hello as JSON.")
    (tmp_path / "benchmark.json").symlink_to(target)
    result = _ran(monkeypatch, capsys, tmp_path)
    if edited:
        _change(target, lambda c: c.update(validation={"exact": "no"}))

    code, err = _attest(monkeypatch, capsys, result)

    assert code == expected, err
    assert result.with_suffix(".preflight.json").exists() is not edited


VERSION_HINT = (
    "; if the file has not changed, an earlier llm-preflight may have made the result "
    "and read this config differently: run the check again"
)
LOW_LATENCY = {
    "name": "preset",
    "prompt": "Reply with ok.",
    "presets": ["low-latency"],
    "validation": {"exact": "ok"},
    "models": [{"provider": "mock", "model": "local", "response": "ok"}],
    "repetitions": 1,
    "warmups": 0,
}


def _as_run_by_2_34_1(result, request_sha256):
    """Drop the source digest, which 2.34.1 did not record, and set the request
    hash that 2.34.1 computed."""

    def edit(data):
        data.pop("source_config_sha256")
        evidence = data["provenance"]
        evidence.pop("evidence_sha256")
        (prompt,) = evidence["prompts"]
        prompt["request_sha256"] = request_sha256
        evidence["evidence_sha256"] = value_fingerprint(evidence)

    _change(result, edit)


def test_attest_config_accepts_an_unchanged_low_latency_config_run_by_2_34_1(
    monkeypatch, capsys, tmp_path
):
    path = _write(tmp_path, LOW_LATENCY)
    result = _ran(monkeypatch, capsys, tmp_path)
    _as_run_by_2_34_1(
        result,
        "6c7bfa6a5be9dde1a23ca5f5a5584a33a51d396059ee13a421c150c53ba2fdf8",  # pragma: allowlist secret
    )

    code, err = _attest(monkeypatch, capsys, result, "--config", path)

    assert code == 0, err
    assert result.with_suffix(".preflight.json").exists()


def test_attest_config_says_an_earlier_version_may_have_read_the_config_differently(
    monkeypatch, capsys, tmp_path
):
    path = _write(tmp_path, {**LOW_LATENCY, "request": {"max_tokens": 50}})
    result = _ran(monkeypatch, capsys, tmp_path)
    # 2.34.1 also sent the preset's max_output_tokens: 256 for this config.
    _as_run_by_2_34_1(
        result,
        "762ff251eb1f4a43474fc5176d8af7d74bac422fcf8d07ab793fd735c9286ff0",  # pragma: allowlist secret
    )

    code, err = _attest(monkeypatch, capsys, result, "--config", path)

    assert code == 2
    assert "the result did not run" in err and "prompts differ" in err
    assert VERSION_HINT in err
    assert not result.with_suffix(".preflight.json").exists()


@pytest.mark.parametrize(
    ("edits", "clause"),
    [
        (("contract",), "its contract differs"),
        (("prompts",), "its prompts differ"),
        (("contract", "prompts"), "its contract and prompts differ"),
        (("contract", "prompts", "routes"), "its contract, prompts and routes differ"),
    ],
    ids=["contract", "prompts", "two", "three"],
)
def test_attest_config_refusal_names_what_differs(
    monkeypatch, capsys, tmp_path, edits, clause
):
    path = _write(tmp_path, PLAIN)
    result = _ran(monkeypatch, capsys, tmp_path)
    changes = {
        "contract": lambda c: c.update(validation={"exact": "no"}),
        "prompts": lambda c: c.update(prompt="Reply with no."),
        "routes": lambda c: c["models"][0].update(model="other"),
    }
    for name in edits:
        _change(path, changes[name])

    code, err = _attest(monkeypatch, capsys, result, "--config", path)

    assert code == 2
    assert f"{path}: {clause}; pass the config" in err


def test_attest_config_refuses_a_changed_prompt_in_a_result_without_a_digest(
    monkeypatch, capsys, tmp_path
):
    path = _write(tmp_path, PLAIN)
    result = _ran(monkeypatch, capsys, tmp_path)
    _change(result, lambda data: data.pop("source_config_sha256"))
    _change(path, lambda c: c.update(prompt="Reply with no."))

    code, err = _attest(monkeypatch, capsys, result, "--config", path)

    assert code == 2 and "prompts differ" in err
    assert not result.with_suffix(".preflight.json").exists()


def test_attest_config_gives_no_version_hint_when_the_result_has_a_digest(
    monkeypatch, capsys, tmp_path
):
    path = _write(tmp_path, PLAIN)
    result = _ran(monkeypatch, capsys, tmp_path)
    _change(path, lambda c: c.update(prompt="Reply with no."))

    code, err = _attest(monkeypatch, capsys, result, "--config", path)

    assert code == 2 and "prompts differ" in err
    assert VERSION_HINT not in err
    assert not result.with_suffix(".preflight.json").exists()


@pytest.mark.parametrize("kind", ["replay", "quick"])
def test_attest_config_gives_no_version_hint_when_the_result_names_no_config(
    monkeypatch, capsys, tmp_path, kind
):
    """This version's replay and quick results have no digest either."""
    path = _write(tmp_path, PLAIN)
    arguments = ["--quick", "Reply with ok.", "--models", "mock:local"]
    if kind == "replay":
        arguments = ["--replay", _ran(monkeypatch, capsys, tmp_path)]
    code, err = _cli(monkeypatch, capsys, *arguments, "--output-dir", kind)
    assert code in {0, 1, 3}, err
    (result,) = (tmp_path / kind).glob("*.json")

    code, err = _attest(monkeypatch, capsys, result, "--config", path)

    assert code == 2 and "the result did not run" in err
    assert "earlier llm-preflight" not in err
    assert not result.with_suffix(".preflight.json").exists()


def _write_naming_files(folder):
    """A config naming a prompt, an image and an env file, each also in an
    environment that the run does not select."""

    def request(name):
        return {"input_images": [{"path": name, "mime_type": "image/png"}]}

    folder.mkdir(exist_ok=True)
    (folder / "top.png").write_bytes(_png(1))
    (folder / "staging.png").write_bytes(_png(2))
    (folder / "staging.txt").write_text("Say hello from staging.")
    for name in ("top.env", "staging.env"):
        (folder / name).write_text("EXAMPLE_SETTING=1\n")
    staging = {
        "env_file": "staging.env",
        "request": request("staging.png"),
        "prompts": [{"name": "greet", "prompt_file": "staging.txt"}],
    }
    return _write(
        folder,
        {
            **CONFIG,
            "env_file": "top.env",
            "request": request("top.png"),
            "environments": {"staging": staging},
        },
    )


NAMED = [
    "greet.txt",
    "staging.txt",
    "top.png",
    "staging.png",
    "top.env",
    "staging.env",
]


def _assert_keeps(monkeypatch, capsys, result, output, *flags):
    before = Path(output).read_bytes()

    code, err = _attest(monkeypatch, capsys, result, "--output", output, *flags)

    assert code == 2
    assert "is a file the benchmark config names; refusing to replace it" in err
    assert Path(output).read_bytes() == before


@pytest.mark.parametrize("name", NAMED)
def test_attest_force_never_replaces_a_file_the_config_names(
    monkeypatch, capsys, tmp_path, name
):
    _write_naming_files(tmp_path)
    result = _ran(monkeypatch, capsys, tmp_path)

    _assert_keeps(monkeypatch, capsys, result, name)


@pytest.mark.parametrize("name", NAMED)
@pytest.mark.parametrize("named_by", ["given", "recorded"])
def test_attest_force_keeps_files_of_both_the_given_and_recorded_config(
    monkeypatch, capsys, tmp_path, named_by, name
):
    _write_naming_files(tmp_path)
    _write_naming_files(tmp_path / "copy")
    result = _ran(monkeypatch, capsys, tmp_path)
    output = f"copy/{name}" if named_by == "given" else name

    _assert_keeps(
        monkeypatch, capsys, result, output, "--config", "copy/benchmark.json"
    )


@pytest.mark.parametrize("name", ["greet.txt", "top.env"])
@pytest.mark.parametrize("reached", ["dotted", "symlink", "hard_link"])
def test_attest_force_never_replaces_a_named_file_reached_another_way(
    monkeypatch, capsys, tmp_path, name, reached
):
    _write_naming_files(tmp_path)
    result = _ran(monkeypatch, capsys, tmp_path)
    output = f"results/../{name}"
    if reached == "symlink":
        output = "other"
        (tmp_path / output).symlink_to(tmp_path / name)
    elif reached == "hard_link":
        output = "other"
        os.link(tmp_path / name, tmp_path / output)

    _assert_keeps(monkeypatch, capsys, result, output)


@pytest.mark.parametrize("folder", ["real", "linked"])
def test_attest_force_keeps_files_beside_a_linked_config_and_its_target(
    monkeypatch, capsys, tmp_path, folder
):
    """A run reads named files beside the link; `attest` records the target."""
    _write_naming_files(tmp_path / "real")
    _write_naming_files(tmp_path / "linked")
    link = tmp_path / "linked/benchmark.json"
    link.unlink()
    link.symlink_to(tmp_path / "real/benchmark.json")
    code, err = _cli(
        monkeypatch, capsys, "linked/benchmark.json", "--output-dir", "results"
    )
    assert code in {0, 1, 3}, err
    (result,) = (tmp_path / "results").glob("*.json")

    _assert_keeps(
        monkeypatch,
        capsys,
        result,
        f"{folder}/top.env",
        "--config",
        "linked/benchmark.json",
    )


@pytest.mark.parametrize("name", ["greet.txt", "top.png", "top.env"])
@pytest.mark.parametrize(
    "reached", ["name", "dotted", "symlink", "hard_link", "linked_folder"]
)
def test_attest_force_never_replaces_a_file_beside_a_linked_config(
    monkeypatch, capsys, tmp_path, reached, name
):
    """A run reads named files beside the link; the result records only the target."""
    _write_naming_files(tmp_path / "real")
    _write_naming_files(tmp_path / "linked")
    link = tmp_path / "linked/benchmark.json"
    link.unlink()
    link.symlink_to(tmp_path / "real/benchmark.json")
    code, err = _cli(
        monkeypatch, capsys, "linked/benchmark.json", "--output-dir", "results"
    )
    assert code in {0, 1, 3}, err
    (result,) = (tmp_path / "results").glob("*.json")
    read = tmp_path / "linked" / name
    before = read.read_bytes()
    output = f"linked/{name}"
    if reached == "dotted":
        output = f"missing/../linked/{name}"
    elif reached == "symlink":
        output = "other"
        (tmp_path / output).symlink_to(read)
    elif reached == "hard_link":
        output = "other"
        os.link(read, tmp_path / output)
    elif reached == "linked_folder":
        (tmp_path / "alias").symlink_to(tmp_path / "linked")
        output = f"alias/{name}"

    code, err = _attest(monkeypatch, capsys, result, "--output", output)

    assert code == 2
    assert "refusing to replace it" in err
    assert read.read_bytes() == before


@pytest.mark.parametrize("flags", [(), ("--config", "benchmark.json")])
@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{}",
        b"not json",
        b"\xff\xfe",
        b'["a list"]',
        b"[" * 100_000,
        json.dumps({"_type": attestation.STATEMENT_TYPE}).encode(),
        json.dumps({"predicateType": attestation.PREDICATE_TYPE}).encode(),
        json.dumps(
            {
                "_type": attestation.STATEMENT_TYPE,
                "predicateType": "https://slsa.dev/provenance/v1",
            }
        ).encode(),
        _test_result_statement(
            {"result": "PASSED", "configuration": [{"name": "unit.yml"}]}
        ),
        _test_result_statement({"configuration": [{"name": "llm-preflight/contract"}]}),
        _test_result_statement({"configuration": {"llm-preflight/evidence": {}}}),
        _test_result_statement({"configuration": ["llm-preflight/evidence", 1]}),
        _test_result_statement({"configuration": [{"name": 1}]}),
        _test_result_statement(["llm-preflight/evidence"]),
        _test_result_statement(None),
    ],
    ids=[
        "empty",
        "object",
        "text",
        "binary",
        "list",
        "deep",
        "no-predicate-type",
        "no-statement-type",
        "other-predicate",
        "foreign-test-result",
        "no-evidence",
        "configuration-object",
        "configuration-strings",
        "name-number",
        "predicate-list",
        "no-predicate",
    ],
)
def test_attest_force_replaces_only_a_preflight_record(
    monkeypatch, capsys, tmp_path, content, flags
):
    _write(tmp_path, PLAIN)
    result = _ran(monkeypatch, capsys, tmp_path)
    other = tmp_path / "other.json"
    other.write_bytes(content)

    code, err = _attest(monkeypatch, capsys, result, "--output", other.name, *flags)

    assert code == 2
    assert "other.json is not a preflight record; refusing to replace it" in err
    assert other.read_bytes() == content


@pytest.mark.parametrize("kind", ["folder", "pipe"])
def test_attest_force_does_not_open_what_is_not_a_regular_file(
    monkeypatch, capsys, tmp_path, kind
):
    _write(tmp_path, PLAIN)
    result = _ran(monkeypatch, capsys, tmp_path)
    if kind == "folder":
        (tmp_path / "other").mkdir()
    else:
        os.mkfifo(tmp_path / "other")

    code, err = _attest(monkeypatch, capsys, result, "--output", "other")

    assert code == 2
    assert "other is not a preflight record; refusing to replace it" in err


def test_attest_force_replaces_the_record_it_wrote(monkeypatch, capsys, tmp_path):
    _write(tmp_path, PLAIN)
    result = _ran(monkeypatch, capsys, tmp_path)
    first = _cli(monkeypatch, capsys, "attest", result, "--output", "proof.json")

    again = _attest(monkeypatch, capsys, result, "--output", "proof.json")

    assert (first[0], again[0]) == (0, 0), (first[1], again[1])


def test_attest_force_replaces_a_record_beside_named_files(
    monkeypatch, capsys, tmp_path
):
    _write_naming_files(tmp_path)
    result = _ran(monkeypatch, capsys, tmp_path)
    _existing_record(tmp_path / "proof.json")

    code, err = _attest(monkeypatch, capsys, result, "--output", "proof.json")

    assert code == 0, err
    assert json.loads((tmp_path / "proof.json").read_text())["predicate"]


@pytest.mark.parametrize(
    "recorded",
    [
        b"not json",
        b"\xff\xfe",
        b"[" * 100_000,
        b'["a list"]',
        b'{"environments": {"a": 1}, "env_file": 2, "prompts": [{"prompt_file": "'
        + b"n" * 5000
        + b'"}]}',
    ],
    ids=["text", "binary", "deep", "list", "odd-names"],
)
def test_attest_force_with_config_replaces_a_record_beside_an_odd_recorded_config(
    monkeypatch, capsys, tmp_path, recorded
):
    path = _write(tmp_path, PLAIN)
    (tmp_path / "copy.json").write_bytes(path.read_bytes())
    result = _ran(monkeypatch, capsys, tmp_path)
    path.write_bytes(recorded)
    _existing_record(tmp_path / "proof.json")

    code, err = _attest(
        monkeypatch, capsys, result, "--config", "copy.json", "--output", "proof.json"
    )

    assert code == 0, err


@pytest.mark.parametrize("kind", ["prompt_file", "env_file", "image"])
def test_attest_force_never_replaces_a_file_named_through_a_missing_folder(
    monkeypatch, capsys, tmp_path, kind
):
    """A run resolves a named path before it opens it."""
    name = {"prompt_file": "greet.txt", "env_file": "top.env", "image": "top.png"}[kind]
    named = f"missing/../{name}"
    config = {**CONFIG}
    if kind == "prompt_file":
        config["prompts"] = [{"name": "greet", "prompt_file": named}]
    elif kind == "env_file":
        config["env_file"] = named
    else:
        config["request"] = {
            "input_images": [{"path": named, "mime_type": "image/png"}]
        }
    (tmp_path / "top.png").write_bytes(_png(1))
    (tmp_path / "top.env").write_text("EXAMPLE_SETTING=1\n")
    _write(tmp_path, config)
    result = _ran(monkeypatch, capsys, tmp_path)

    _assert_keeps(monkeypatch, capsys, result, name)


@pytest.mark.parametrize(
    ("name", "role"),
    [
        ("greet.txt", "a file the benchmark config names"),
        ("benchmark.json", "the benchmark config"),
        ("result", "the result itself"),
    ],
)
def test_attest_force_never_replaces_a_file_reached_through_a_missing_folder(
    monkeypatch, capsys, tmp_path, name, role
):
    """Writing the record would create the folder and reach the file."""
    _write(tmp_path, CONFIG)
    result = _ran(monkeypatch, capsys, tmp_path)
    target = result if name == "result" else tmp_path / name
    before = target.read_bytes()
    output = f"missing/../{target.relative_to(tmp_path) if name == 'result' else name}"

    code, err = _attest(monkeypatch, capsys, result, "--output", output)

    assert code == 2
    assert f"is {role}; refusing to replace it" in err
    assert target.read_bytes() == before
    assert not (tmp_path / "missing").exists()


def test_attest_force_checks_every_name_beside_one_that_cannot_be_resolved(
    monkeypatch, capsys, tmp_path
):
    path = _write(tmp_path, CONFIG)
    result = _ran(monkeypatch, capsys, tmp_path)
    (tmp_path / "loop").symlink_to("loop")
    odd = {name: {"env_file": name} for name in ("\0", "loop", "n" * 5000)}
    _change(path, lambda c: c.update(environments=odd, env_file="greet.txt"))

    _assert_keeps(monkeypatch, capsys, result, "greet.txt")


DEFAULT_ROLE = "is the env file a run of the benchmark config reads by default"


def _write_default_env(folder):
    path = folder / ".env.production"
    path.write_text("EXAMPLE_SETTING=1\n")
    return path


def _assert_keeps_default(monkeypatch, capsys, result, output, *flags):
    # `output` may pass through a folder that does not exist.
    target = Path(os.path.normpath(output))
    before = target.read_bytes()

    code, err = _attest(
        monkeypatch, capsys, result, "--output", output, "--force", *flags
    )

    assert code == 2
    assert DEFAULT_ROLE in err
    assert target.read_bytes() == before


@pytest.mark.parametrize("reached", ["name", "dotted", "symlink", "hard_link"])
def test_attest_force_never_replaces_the_default_env_file(
    monkeypatch, capsys, tmp_path, reached
):
    _write(tmp_path, CONFIG)
    default = _write_default_env(tmp_path)
    result = _ran(monkeypatch, capsys, tmp_path)
    output = default.name
    if reached == "dotted":
        output = f"missing/../{default.name}"
    elif reached == "symlink":
        output = "other"
        (tmp_path / output).symlink_to(default)
    elif reached == "hard_link":
        output = "other"
        os.link(default, tmp_path / output)

    _assert_keeps_default(monkeypatch, capsys, result, output)


@pytest.mark.parametrize("named_by", ["given", "recorded"])
def test_attest_force_keeps_the_default_env_file_of_either_config(
    monkeypatch, capsys, tmp_path, named_by
):
    (tmp_path / "copy").mkdir()
    for folder in (tmp_path, tmp_path / "copy"):
        _write(folder, CONFIG)
        _write_default_env(folder)
    (tmp_path / "copy/greet.txt").write_bytes((tmp_path / "greet.txt").read_bytes())
    result = _ran(monkeypatch, capsys, tmp_path)
    output = "copy/.env.production" if named_by == "given" else ".env.production"

    _assert_keeps_default(
        monkeypatch, capsys, result, output, "--config", "copy/benchmark.json"
    )


def test_attest_force_keeps_the_default_env_file_when_environments_name_others(
    monkeypatch, capsys, tmp_path
):
    """A run with no environment still reads the default."""
    path = _write(tmp_path, CONFIG)
    _write_default_env(tmp_path)
    result = _ran(monkeypatch, capsys, tmp_path)
    environments = {"staging": {"env_file": "staging.env"}}
    _change(path, lambda c: c.update(environments=environments))

    _assert_keeps_default(monkeypatch, capsys, result, ".env.production")


def test_attest_force_keeps_the_default_env_file_beside_a_linked_config_target(
    monkeypatch, capsys, tmp_path
):
    """A run looks for the default beside the file the link reaches."""
    for folder in ("real", "linked"):
        (tmp_path / folder).mkdir()
    target = _write(tmp_path / "real", CONFIG)
    (tmp_path / "linked/benchmark.json").symlink_to(target)
    (tmp_path / "linked/greet.txt").write_bytes(
        (tmp_path / "real/greet.txt").read_bytes()
    )
    _write_default_env(tmp_path / "real")
    code, err = _cli(
        monkeypatch, capsys, "linked/benchmark.json", "--output-dir", "results"
    )
    assert code in {0, 1, 3}, err
    (result,) = (tmp_path / "results").glob("*.json")

    _assert_keeps_default(
        monkeypatch,
        capsys,
        result,
        "real/.env.production",
        "--config",
        "linked/benchmark.json",
    )


def test_attest_force_keeps_a_default_env_file_no_run_reads(
    monkeypatch, capsys, tmp_path
):
    """No run reads it, but it is not a preflight record either."""
    _write_naming_files(tmp_path)
    result = _ran(monkeypatch, capsys, tmp_path)
    default = _write_default_env(tmp_path)
    before = default.read_bytes()

    code, err = _attest(monkeypatch, capsys, result, "--output", default.name)

    assert code == 2
    assert "is not a preflight record; refusing to replace it" in err
    assert default.read_bytes() == before


@pytest.mark.parametrize("scope", ["request", "prompts"])
def test_gate_fingerprints_environment_images_as_the_run_does(
    monkeypatch, capsys, tmp_path, scope
):
    request = {"input_images": [{"path": "staging.png", "mime_type": "image/png"}]}
    overlay = {"request": request}
    config = {**PLAIN}
    if scope == "prompts":
        overlay = {
            "prompts": [{"name": "read", "prompt": "Read this.", "request": request}]
        }
        # Without this the top-level prompt runs and the list never does.
        config["profiles"] = "read"
    (tmp_path / "staging.png").write_bytes(_png(1))
    _write(tmp_path, {**config, "environments": {"staging": overlay}})
    result = _ran(monkeypatch, capsys, tmp_path, "--env", "staging")
    recorded = json.loads(result.read_text())["provenance"]["prompts"]
    selection = {"environment": "staging"}
    path = tmp_path / "benchmark.json"

    assert attestation.current_fingerprints(path, selection)["prompts"] == recorded
    (tmp_path / "staging.png").write_bytes(_png(2))
    assert attestation.current_fingerprints(path, selection)["prompts"] != recorded


def test_loaded_config_without_images_records_no_config_dir(
    monkeypatch, capsys, tmp_path
):
    _write(tmp_path, PLAIN)

    result = _ran(monkeypatch, capsys, tmp_path)

    assert "_config_dir" not in json.loads(result.read_text())["source_config"]
