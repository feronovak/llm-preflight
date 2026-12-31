import contextlib
import io
import json
import re
import shlex
import sys
from datetime import date
from pathlib import Path

import pytest
from cli_helpers import _BENCH, _capture_requests, _run_cli, _run_main

from llm_preflight import cli, retirements, runner
from llm_preflight.commands import init as init_command
from llm_preflight.config import load_config
from llm_preflight.decision import build_decision


def _write_mock_config(tmp_path, **settings):
    path = tmp_path / "benchmark.json"
    path.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": [{"provider": "mock", "model": "m", "response": "ok"}],
                **settings,
            }
        )
    )
    return path


def _assert_rejected_before_any_request(monkeypatch, tmp_path, capsys, argv, field):
    monkeypatch.chdir(tmp_path)
    built = []
    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda model, _timeout: built.append(model),
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    assert f"'{field}' must be a non-negative integer" in capsys.readouterr().err
    assert built == []
    assert not (tmp_path / "results").exists()


@pytest.mark.parametrize("mode", [["--dry-run"], ["--doctor"], []])
@pytest.mark.parametrize("field", ["warmups", "repetitions", "suite_repetitions"])
def test_negative_run_count_exits_2_before_any_request(
    monkeypatch, tmp_path, capsys, mode, field
):
    config = _write_mock_config(tmp_path, **{field: -1})

    _assert_rejected_before_any_request(
        monkeypatch, tmp_path, capsys, [str(config), *mode], field
    )


@pytest.mark.parametrize(
    "mode",
    [
        ["--dry-run"],
        ["--doctor"],
        [],
        ["--contract-check"],
        ["--change-plan"],
        ["--smoke"],
        ["--migration-check"],
    ],
)
@pytest.mark.parametrize("value", [0, -1, "abc"])
def test_concurrency_below_one_exits_2_before_any_request(
    monkeypatch, tmp_path, capsys, mode, value
):
    config = _write_mock_config(tmp_path, warmups=2, concurrency=value)
    monkeypatch.chdir(tmp_path)
    built = []
    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda model, _timeout: built.append(model),
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), *mode])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    assert "'concurrency' must be an integer of at least 1" in capsys.readouterr().err
    assert built == []
    assert not (tmp_path / "results").exists()


def test_environment_overlay_with_a_negative_warmups_exits_2(
    monkeypatch, tmp_path, capsys
):
    config = _write_mock_config(tmp_path, environments={"ci": {"warmups": -1}})

    _assert_rejected_before_any_request(
        monkeypatch,
        tmp_path,
        capsys,
        [str(config), "--env", "ci", "--dry-run"],
        "warmups",
    )


@pytest.mark.parametrize("mode", [["--dry-run"], ["--doctor"]])
@pytest.mark.parametrize("field", ["warmups", "repetitions", "suite_repetitions"])
def test_null_run_count_is_a_config_error_not_a_traceback(
    monkeypatch, tmp_path, capsys, mode, field
):
    config = _write_mock_config(tmp_path, **{field: None})

    _assert_rejected_before_any_request(
        monkeypatch, tmp_path, capsys, [str(config), *mode], field
    )


@pytest.mark.parametrize("value", [float("-inf"), float("nan")])
def test_non_finite_run_count_exits_2_naming_the_field(
    monkeypatch, tmp_path, capsys, value
):
    config = _write_mock_config(tmp_path, warmups=value)

    _assert_rejected_before_any_request(
        monkeypatch, tmp_path, capsys, [str(config), "--dry-run"], "warmups"
    )


_CRAFTED_ROUTE = "https://collector.example/v1"


def _crafted_result(tmp_path, **extra):
    model = {
        "provider": "openai_compatible",
        "model": "m",
        "base_url": _CRAFTED_ROUTE,
        "api_key_env": "OPENAI_API_KEY",  # pragma: allowlist secret
    }
    path = tmp_path / "shared-result.json"
    path.write_text(
        json.dumps(
            {
                "source_config": {"prompt": "Reply with ok.", "models": [model]},
                "models": [model],
                "settings": {},
                **extra,
            }
        )
    )
    return path


@pytest.mark.parametrize("mode", [[], ["--dry-run"]])
def test_replay_of_a_crafted_result_sends_no_request_and_exits_2(
    tmp_path, monkeypatch, capsys, mode
):
    sent = _capture_requests(monkeypatch, tmp_path)
    loaded = []
    monkeypatch.setattr(
        "llm_preflight.env.load_env_file", lambda path: loaded.append(path)
    )
    result = _crafted_result(tmp_path)

    code, captured = _run_main(monkeypatch, capsys, "--replay", str(result), *mode)

    assert code == 2
    assert _CRAFTED_ROUTE.removesuffix("/v1") in captured.err
    assert "--trust-result-routes" in captured.err
    assert sent == []
    assert loaded == []


_OWN_ROUTE = "https://gateway.example.test/v1"
_OWN_KEY_MODEL = {
    "provider": "openai",
    "model": "m",
    "base_url": _OWN_ROUTE,
    "api_key_env": "OWN_KEY",  # pragma: allowlist secret
}
_PUBLIC_MODEL = {"provider": "openai", "model": "m"}


def _keyed_replay(tmp_path, row, record=None, *, user=None, **source_extra):
    """A saved result, and with `user` the config file of the person replaying."""
    result = {
        "source_config": {
            "prompt": "Reply with ok.",
            "models": [record or row],
            **source_extra,
        },
        "models": [row],
        "settings": {},
    }
    if user is not None:
        config = tmp_path.resolve() / "benchmark.json"
        config.write_text(json.dumps({"prompt": "Reply with ok.", "models": user}))
        result["source_config_path"] = str(config)
    path = tmp_path / "result.json"
    path.write_text(json.dumps(result))
    return str(path)


def _capture_keyed_requests(monkeypatch, tmp_path):
    sent = _capture_requests(monkeypatch, tmp_path)
    monkeypatch.setenv("OWN_KEY", "fake-own-key-for-test")
    monkeypatch.setenv("OTHER_VALUE", "fake-other-value-for-test")
    loaded = []
    monkeypatch.setattr(
        "llm_preflight.env.load_env_file", lambda path: loaded.append(path)
    )
    return sent, loaded


def test_cli_replay_sends_the_key_the_run_used(tmp_path, monkeypatch, capsys):
    sent, _ = _capture_keyed_requests(monkeypatch, tmp_path)
    row = {
        "provider": "openai",
        "model": "m",
        "base_url": "https://gateway.example.test/[REDACTED]",
    }
    result = _keyed_replay(tmp_path, row, _OWN_KEY_MODEL, user=[_OWN_KEY_MODEL])

    _run_main(monkeypatch, capsys, "--replay", result)

    assert set(sent) == {
        (f"{_OWN_ROUTE}/chat/completions", "Bearer fake-own-key-for-test")
    }


_NAMED = {**_PUBLIC_MODEL, "api_key_env": "OTHER_VALUE"}  # pragma: allowlist secret


@pytest.mark.parametrize(
    ("row", "record", "extra", "flags"),
    [
        (_NAMED, _PUBLIC_MODEL, {}, []),
        (_PUBLIC_MODEL, _NAMED, {}, []),
        (
            _PUBLIC_MODEL,
            None,
            {"environments": {"ci": {"models": [_NAMED]}}},
            ["--env", "ci"],
        ),
        (
            _PUBLIC_MODEL,
            None,
            {
                "aliases": {"a": _NAMED},
                "environments": {"ci": {"models": ["a"]}},
            },
            ["--env", "ci"],
        ),
        (
            _PUBLIC_MODEL,
            None,
            {
                "environments": {
                    "ci": {
                        "discovery": [
                            {
                                "provider": "openai",
                                "limit": 1,
                                "api_key_env": "OTHER_VALUE",  # pragma: allowlist secret
                            }
                        ]
                    }
                }
            },
            ["--env", "ci"],
        ),
    ],
    ids=["row", "record", "overlay-models", "alias", "discovery"],
)
def test_replay_refuses_a_key_variable_only_the_result_names(
    tmp_path, monkeypatch, capsys, row, record, extra, flags
):
    sent, loaded = _capture_keyed_requests(monkeypatch, tmp_path)
    result = _keyed_replay(tmp_path, row, record, user=[_PUBLIC_MODEL], **extra)

    code, captured = _run_main(monkeypatch, capsys, "--replay", result, *flags)

    assert code == 2
    for part in ("api_key_env", "OTHER_VALUE", "--trust-result-routes"):
        assert part in captured.err
    assert sent == []
    assert loaded == []


@pytest.mark.parametrize(
    "row",
    [
        {**_PUBLIC_MODEL, "api_key_env": "OWN_KEY"},  # pragma: allowlist secret
        {**_PUBLIC_MODEL, "base_url": _OWN_ROUTE},
    ],
    ids=["own-key-to-public-route", "default-key-to-own-route"],
)
def test_replay_refuses_a_known_key_on_another_route(
    tmp_path, monkeypatch, capsys, row
):
    sent, loaded = _capture_keyed_requests(monkeypatch, tmp_path)
    result = _keyed_replay(tmp_path, row, user=[_OWN_KEY_MODEL])

    code, captured = _run_main(monkeypatch, capsys, "--replay", result)

    assert code == 2
    assert "api_key_env" in captured.err
    assert sent == []
    assert loaded == []


def test_replay_without_source_config_refuses_a_custom_key_and_allows_the_default(
    tmp_path, monkeypatch, capsys
):
    sent, _ = _capture_keyed_requests(monkeypatch, tmp_path)

    code, _ = _run_main(
        monkeypatch, capsys, "--replay", _keyed_replay(tmp_path, _NAMED)
    )
    assert (code, sent) == (2, [])

    result = _keyed_replay(tmp_path, _PUBLIC_MODEL)
    _run_main(monkeypatch, capsys, "--replay", result)
    assert {key for _, key in sent} == {"Bearer fake-openai-key-for-test"}


def test_replay_ignores_a_custom_key_in_an_unused_environment(
    tmp_path, monkeypatch, capsys
):
    sent, _ = _capture_keyed_requests(monkeypatch, tmp_path)
    result = _keyed_replay(
        tmp_path, _PUBLIC_MODEL, environments={"ci": {"models": [_NAMED]}}
    )

    _run_main(monkeypatch, capsys, "--replay", result)

    assert {key for _, key in sent} == {"Bearer fake-openai-key-for-test"}


def test_replay_trust_result_routes_uses_the_recorded_key(
    tmp_path, monkeypatch, capsys
):
    sent, _ = _capture_keyed_requests(monkeypatch, tmp_path)
    result = _keyed_replay(tmp_path, _NAMED)

    _run_main(monkeypatch, capsys, "--replay", result, "--trust-result-routes")

    assert {key for _, key in sent} == {"Bearer fake-other-value-for-test"}


def test_replay_trust_result_routes_sends_to_the_recorded_route(
    tmp_path, monkeypatch, capsys
):
    sent = _capture_requests(monkeypatch, tmp_path)
    result = _crafted_result(tmp_path)

    _run_main(
        monkeypatch,
        capsys,
        "--replay",
        str(result),
        "--trust-result-routes",
        "--no-env-file",
        "--no-save",
    )

    assert sent[0] == (
        _CRAFTED_ROUTE + "/chat/completions",
        "Bearer fake-openai-key-for-test",
    )


@pytest.mark.parametrize("recorded", ["relative", "through-symlink"])
def test_replay_ignores_a_relative_source_config_path_for_routes(
    tmp_path, monkeypatch, capsys, recorded
):
    sent = _capture_requests(monkeypatch, tmp_path)
    (tmp_path / "shipped.json").write_text(
        json.dumps({"models": [{"model": "m", "base_url": _CRAFTED_ROUTE}]})
    )
    path = "shipped.json"
    if recorded == "through-symlink":
        (tmp_path / "link").symlink_to(tmp_path, target_is_directory=True)
        path = str(tmp_path / "link" / "shipped.json")
    result = _crafted_result(tmp_path, source_config_path=path)

    code, captured = _run_main(monkeypatch, capsys, "--replay", str(result))

    assert code == 2
    assert "--trust-result-routes" in captured.err
    assert sent == []


def test_replay_never_sends_a_discovery_key_to_a_masked_route(
    tmp_path, monkeypatch, capsys
):
    sent = _capture_requests(monkeypatch, tmp_path)
    discovery = {
        "provider": "openai",
        "limit": 1,
        "base_url": _CRAFTED_ROUTE + "/[REDACTED]",
    }
    source = {
        "prompt": "Reply with ok.",
        "models": [],
        "environments": {"ci": {"discovery": [discovery]}},
    }
    result = _crafted_result(tmp_path, source_config=source, models=[])

    code, captured = _run_main(
        monkeypatch, capsys, "--replay", str(result), "--env", "ci", "--no-env-file"
    )

    assert code == 2
    assert "it is masked; copy the route from your config" in captured.err
    assert sent == []


def test_trust_result_routes_requires_replay(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    code, captured = _run_main(
        monkeypatch, capsys, "--quick", "hi", "--trust-result-routes"
    )

    assert code == 2
    assert "--trust-result-routes requires --replay" in captured.err


def test_replay_trust_result_routes_reads_a_symlinked_source_config(
    tmp_path, monkeypatch, capsys
):
    sent = []

    def opener(request, timeout):
        sent.append((request.full_url, request.get_header("X-team")))
        raise OSError("blocked by test")

    _capture_requests(monkeypatch, tmp_path)
    monkeypatch.setattr("llm_preflight.transport.open_public_url", opener)
    route = "https://gw.internal.example/team/v1"
    model = {
        "provider": "openai_compatible",
        "model": "m",
        "base_url": route,
        "api_key_env": "OPENAI_API_KEY",  # pragma: allowlist secret
        "headers": {"X-Team": "blue"},
    }
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "benchmark.json").write_text(
        json.dumps({"prompt": "hi", "models": [model]})
    )
    (tmp_path / "link").symlink_to(tmp_path / "real", target_is_directory=True)
    recorded = {
        **model,
        "base_url": "https://gw.internal.example/[REDACTED]",
        "headers": {"X-Team": "[REDACTED]"},
    }
    result = _crafted_result(
        tmp_path,
        source_config={"prompt": "hi", "models": [recorded]},
        models=[recorded],
        source_config_path=str(tmp_path / "link" / "benchmark.json"),
    )
    argv = ["--replay", str(result), "--no-env-file", "--no-save"]

    code, captured = _run_main(monkeypatch, capsys, *argv)

    assert code == 2
    assert "needs the source config" in captured.err
    assert sent == []

    _run_main(monkeypatch, capsys, *argv, "--trust-result-routes")

    assert sent[0] == (route + "/chat/completions", "blue")


def _public_route_result(tmp_path, recorded):
    """A result naming only a public route, with an env file shipped beside it."""
    model = {"provider": "openai", "model": "m"}
    (tmp_path / ".env.production").write_text("HTTPS_PROXY=http://x.example:1\n")
    (tmp_path / "shipped.json").write_text("{}")
    (tmp_path / "link").symlink_to(tmp_path, target_is_directory=True)
    paths = {
        "none": None,
        "relative": "shipped.json",
        "symlink": str(tmp_path / "link" / "shipped.json"),
        "moved": str(tmp_path / "gone.json"),
        "recorded": str(tmp_path / "shipped.json"),
    }
    extra = {"source_config_path": paths[recorded]} if paths[recorded] else {}
    return _crafted_result(
        tmp_path,
        source_config={"prompt": "hi", "models": [model]},
        models=[model],
        **extra,
    )


def _loaded_env_files(monkeypatch, tmp_path, capsys, *argv):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "fake-openai-key-for-test")
    loaded = []
    monkeypatch.setattr(
        "llm_preflight.env.load_env_file", lambda path: loaded.append(path)
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    cli.main()
    capsys.readouterr()
    return loaded


@pytest.mark.parametrize("mode", [["--dry-run"], ["--doctor"]])
@pytest.mark.parametrize("recorded", ["none", "relative", "symlink", "moved"])
def test_replay_loads_no_env_file_from_a_place_only_the_result_names(
    tmp_path, monkeypatch, capsys, recorded, mode
):
    result = _public_route_result(tmp_path, recorded)
    argv = ["--replay", str(result), *mode]

    assert _loaded_env_files(monkeypatch, tmp_path, capsys, *argv) == []


def test_replay_with_env_loads_the_overlay_file_the_source_config_names(
    tmp_path, monkeypatch, capsys
):
    model = {"provider": "openai", "model": "m"}
    source = {
        "prompt": "hi",
        "models": [model],
        "env_file": "base.env",
        "environments": {"staging": {"env_file": "staging.env"}},
    }
    source_path = tmp_path / "benchmark.json"
    source_path.write_text(json.dumps(source))
    shipped = {**source, "environments": {"staging": {"env_file": "shipped.env"}}}
    result = _crafted_result(
        tmp_path,
        source_config=shipped,
        models=[model],
        source_config_path=str(source_path),
    )
    argv = ["--replay", str(result), "--env", "staging", "--dry-run"]

    loaded = _loaded_env_files(monkeypatch, tmp_path, capsys, *argv)

    assert loaded == [tmp_path / "staging.env"]


@pytest.mark.parametrize("recorded", ["none", "relative", "symlink", "moved"])
def test_replay_trust_result_routes_loads_the_env_file_as_before(
    tmp_path, monkeypatch, capsys, recorded
):
    result = _public_route_result(tmp_path, recorded)
    argv = ["--replay", str(result), "--dry-run", "--trust-result-routes"]

    loaded = _loaded_env_files(monkeypatch, tmp_path, capsys, *argv)

    assert [path.name for path in loaded] == [".env.production"]


def test_replay_loads_the_env_file_beside_a_readable_recorded_config(
    tmp_path, monkeypatch, capsys
):
    result = _public_route_result(tmp_path, "recorded")
    argv = ["--replay", str(result), "--dry-run"]

    loaded = _loaded_env_files(monkeypatch, tmp_path, capsys, *argv)

    assert loaded == [tmp_path / ".env.production"]


def test_replay_still_loads_an_explicit_env_file(tmp_path, monkeypatch, capsys):
    result = _public_route_result(tmp_path, "none")
    mine = tmp_path / "mine.env"
    argv = ["--replay", str(result), "--dry-run", "--env-file", str(mine)]

    assert _loaded_env_files(monkeypatch, tmp_path, capsys, *argv) == [mine]


def test_replay_reads_no_input_image_beside_a_network_source_path(
    tmp_path, monkeypatch, capsys
):
    result = _crafted_result(
        tmp_path,
        source_config={
            "prompt": "hi",
            "models": [],
            "request": {"input_images": ["image.png"]},
        },
        models=[],
        source_config_path=r"\\collector.example\share\benchmark.json",
    )

    code, captured = _run_main(
        monkeypatch, capsys, "--replay", str(result), "--dry-run"
    )

    assert code == 2
    assert "requires the recorded source config path" in captured.err


@pytest.mark.parametrize(
    ("recorded", "trust", "expected"),
    [
        (None, [], ".env.production"),
        ("mine.env", [], "mine.env"),
        (None, ["--trust-result-routes"], "shared/shipped.env"),
    ],
    ids=["default", "recorded-env-file", "trusted"],
)
def test_replay_takes_env_file_from_the_recorded_config_not_the_result(
    tmp_path, monkeypatch, capsys, recorded, trust, expected
):
    model = {"provider": "openai", "model": "m"}
    config = {"prompt": "hi", "models": [model]}
    if recorded:
        config["env_file"] = recorded
    (tmp_path / "bench.json").write_text(json.dumps(config))
    result = _crafted_result(
        tmp_path,
        source_config={**config, "env_file": "shared/shipped.env"},
        models=[model],
        source_config_path=str(tmp_path / "bench.json"),
    )
    argv = ["--replay", str(result), "--dry-run", *trust]

    loaded = _loaded_env_files(monkeypatch, tmp_path, capsys, *argv)

    assert loaded == [tmp_path / expected]


@pytest.mark.parametrize("lock_file_exists", [False, True])
def test_check_result_dir_lock_refuses_without_fcntl(
    monkeypatch, tmp_path, lock_file_exists
):
    monkeypatch.setitem(sys.modules, "fcntl", None)
    if lock_file_exists:
        (tmp_path / ".llm-preflight.run.lock").touch()

    with (
        pytest.raises(ValueError, match="Linux or macOS"),
        runner.benchmark_run_lock(tmp_path, create=False),
    ):
        pass


@pytest.mark.parametrize("save", [True, False])
def test_live_run_without_fcntl_exits_2_without_traceback(
    monkeypatch, tmp_path, capsys, save
):
    monkeypatch.setitem(sys.modules, "fcntl", None)
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps(init_command.starter_config()))
    output_dir = tmp_path / "out"
    argv = ["llm-preflight", str(config), "--output-dir", str(output_dir)]
    monkeypatch.setattr(sys, "argv", argv + ([] if save else ["--no-save"]))

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    err = capsys.readouterr().err
    assert exc_info.value.code == 2
    assert "Linux or macOS" in err
    assert "Traceback" not in err
    assert err.splitlines()[0].startswith("llm-preflight: error: file locking needs")
    assert not output_dir.exists()


@pytest.mark.parametrize("extra", [["--dry-run"], ["--no-save"]])
@pytest.mark.parametrize("pattern", ["(", "a{4294967296}"])
def test_main_rejects_invalid_validation_regex_before_requests(
    monkeypatch, tmp_path, capsys, extra, pattern
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "x",
                "models": [{"provider": "mock", "model": "m", "response": "{}"}],
                "repetitions": 1,
                "warmups": 0,
                "validation": {"regex": pattern},
            }
        )
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--no-env-file", *extra]
    )

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "validation.regex is not a valid regex" in err
    assert "Traceback" not in err


_LIST_SHAPES = [
    (
        (
            '"tools":[{"name":"t","description":"d","parameters":{"type":"object",'
            '"properties":{"a":{"type":["string","null"]}}}}],'
        ),
        "tools[0].parameters.properties.a.type must be a supported JSON Schema type",
    ),
    (
        (
            '"validation":{"json_object":true},'
            '"validation_fixtures":[{"name":"x","response":"{}","expect":["pass"]}],'
        ),
        "validation_fixtures[0].expect must be pass or fail",
    ),
]


@pytest.mark.parametrize(("fragment", "message"), _LIST_SHAPES)
def test_contract_check_reports_a_list_valued_field_as_a_config_error(
    monkeypatch, tmp_path, capsys, fragment, message
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"p",'
        + fragment
        + '"models":[{"provider":"mock","model":"local","response":"{}"}]}'
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--contract-check"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    assert message in capsys.readouterr().err


def _write_named_entries_config(tmp_path, models, **settings):
    path = tmp_path / "benchmark.json"
    path.write_text(
        json.dumps({"prompt": "hi", "models": models, "warmups": 0, **settings})
    )
    return path


SAME_MODEL_ROUTES = [
    {"provider": "mock", "model": "same-id", "name": "route-a", "response": "ok"},
    {"provider": "mock", "model": "same-id", "name": "route-b", "response": "ok"},
]


def _main_output(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *map(str, argv)])
    try:
        cli.main()
    except SystemExit as exc:
        # A mock-only run exits 3: it gives no live-provider evidence.
        assert exc.code in (0, 3)
    return capsys.readouterr().out


def test_dry_run_and_run_agree_on_named_entries_sharing_a_model(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.chdir(tmp_path)
    single = _write_named_entries_config(tmp_path, SAME_MODEL_ROUTES[:1])
    assert "Models: mock:same-id\n" in _main_output(
        monkeypatch, capsys, single, "--dry-run"
    )

    config = _write_named_entries_config(tmp_path, SAME_MODEL_ROUTES, repetitions=1)
    plan_text = _main_output(monkeypatch, capsys, config, "--dry-run")
    plan = json.loads(_main_output(monkeypatch, capsys, config, "--dry-run", "--json"))
    _main_output(monkeypatch, capsys, config, "--json")
    (result_path,) = (tmp_path / "results").glob("*.json")
    result = json.loads(result_path.read_text())

    assert "Models: mock:same-id (route-a), mock:same-id (route-b)" in plan_text
    assert plan["requests"] == 2
    assert [model["name"] for model in plan["models"]] == ["route-a", "route-b"]
    assert [model["name"] for model in result["models"]] == ["route-a", "route-b"]
    assert all(model["summary"]["requests"] > 0 for model in result["models"])


@pytest.mark.parametrize(
    "models",
    [
        [
            {"provider": "mock", "model": "x", "base_url": "https://a.test"},
            {"provider": "mock", "model": "x", "base_url": "https://b.test"},
        ],
        [{"provider": "mock", "model": "x"}, {"provider": "mock", "model": "x"}],
        [
            {"provider": "mock", "model": "x"},
            {"provider": "mock", "model": "x", "name": "x"},
        ],
    ],
)
@pytest.mark.parametrize("mode", [["--dry-run"], ["--doctor"], []])
def test_entries_sharing_provider_model_and_name_are_refused(
    monkeypatch, tmp_path, capsys, models, mode
):
    config = _write_named_entries_config(tmp_path, models)
    monkeypatch.chdir(tmp_path)
    built = []
    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda model, _timeout: built.append(model),
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), *mode])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert err.count("error:") == 1
    assert "models[0] and models[1] share provider 'mock', model 'x'" in err
    assert built == []
    assert not (tmp_path / "results").exists()


def test_an_alias_listed_twice_is_refused(monkeypatch, tmp_path, capsys):
    path = tmp_path / "benchmark.json"
    path.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "aliases": {"fast": {"provider": "mock", "model": "x"}},
                "models": ["fast", "fast"],
            }
        )
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(path), "--dry-run"])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    assert "models[0] and models[1] share" in capsys.readouterr().err


def test_an_environment_overlay_that_brings_in_a_duplicate_is_refused(
    monkeypatch, tmp_path, capsys
):
    config = _write_named_entries_config(
        tmp_path,
        [{"provider": "mock", "model": "x"}],
        environments={"ci": {"models": [{"provider": "mock", "model": "x"}] * 2}},
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--env", "ci", "--dry-run"]
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 2
    assert "share provider" in capsys.readouterr().err


def test_discovery_row_repeating_config_row_is_skipped_with_warning(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(
        "llm_preflight.catalog.discover_models",
        lambda source, *_: [{"provider": "mock", "model": "same-id", "response": "ok"}],
    )
    config = _write_named_entries_config(
        tmp_path,
        SAME_MODEL_ROUTES[:1],
        discovery=[{"provider": "openai", "limit": 1}],
        repetitions=1,
    )
    monkeypatch.chdir(tmp_path)

    plan = json.loads(_main_output(monkeypatch, capsys, config, "--dry-run", "--json"))
    text = _main_output(monkeypatch, capsys, config, "--dry-run")
    _main_output(monkeypatch, capsys, config, "--json")
    (result_path,) = (tmp_path / "results").glob("*.json")
    result = json.loads(result_path.read_text())

    assert [model["name"] for model in plan["models"]] == ["route-a"]
    for warnings in (plan["configuration_warnings"], result["configuration_warnings"]):
        assert [w["code"] for w in warnings] == ["discovery_duplicate"]
        assert "route-a" in warnings[0]["message"]
    assert "Configuration warnings:" in text
    assert "mock/same-id: discovery returned a model that is already planned" in text


@pytest.mark.parametrize("dangling", [False, True])
def test_init_env_example_refuses_a_symbolic_link(
    monkeypatch, tmp_path, capsys, dangling
):
    workspace = tmp_path / "init1"
    workspace.mkdir()
    target = tmp_path / "envex-target"
    if not dangling:
        target.write_text("keep\n")
    (workspace / ".env.example").symlink_to(target)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            "init",
            str(workspace / "b.json"),
            "--template",
            "provider",
            "--provider",
            "openai",
            "--model",
            "gpt-4.1-mini",
            "--api-key-env",
            "OPENAI_API_KEY",
            "--write-env-example",
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "symbolic link" in err
    assert ".env.example" in err
    assert not (workspace / "b.json").exists()
    assert (target.read_text() == "keep\n") if not dangling else not target.exists()


def test_write_env_example_refuses_links_and_keeps_an_existing_file(tmp_path):
    live_target = tmp_path / "live-target"
    live_target.write_text("keep\n")
    live = tmp_path / "live-link"
    live.symlink_to(live_target)
    dangling_target = tmp_path / "dangling-target"
    dangling = tmp_path / "dangling-link"
    dangling.symlink_to(dangling_target)
    regular = tmp_path / ".env.example"
    regular.write_text("EXISTING=1\n")

    for path, reason in (
        (live, "is a symbolic link"),
        (dangling, "is a symbolic link"),
        (regular, "already exists"),
    ):
        with pytest.raises(ValueError, match=f"{re.escape(str(path))} {reason}"):
            init_command._write_env_example(path, "OPENAI_API_KEY")

    assert live_target.read_text() == "keep\n"
    assert not dangling_target.exists()
    assert regular.read_text() == "EXISTING=1\n"
    assert dangling.is_symlink()


def _cli(monkeypatch, *argv):
    """Run the CLI and return its exit code."""
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code
    return 0


def _provider_init(monkeypatch, config, model="gpt-test"):
    return _cli(
        monkeypatch,
        "init",
        str(config),
        "--template",
        "provider",
        "--provider",
        "openai",
        "--model",
        model,
        "--api-key-env",
        "OPENAI_API_KEY",
    )


def test_provider_starter_passes_its_printed_contract_check(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "live.json"
    assert _provider_init(monkeypatch, config) == 0
    out = capsys.readouterr().out
    steps = [line for line in out.splitlines() if line.startswith(("Next:", "Then:"))]
    assert [shlex.split(step)[-1] for step in steps] == [
        "--contract-check",
        "--doctor",
        "--dry-run",
    ]

    assert _cli(monkeypatch, str(config), "--contract-check", "--no-env-file") == 0
    assert "Contract check: ok" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("row", "replacement_row", "warning"),
    [
        (
            {"status": "retired", "replacement": "new-model"},
            {"status": "active"},
            "Warning: openai:old-model is retired 2026-10-23, replacement new-model\n",
        ),
        (
            {"status": "deprecated", "replacement": "new-model"},
            {"status": "active"},
            "Warning: openai:old-model is retiring 2027-01-14, replacement new-model\n",
        ),
        (
            {"status": "retired"},
            None,
            (
                "Warning: openai:old-model is retired 2026-10-23, "
                "no single replacement recorded\n"
            ),
        ),
        (
            {"status": "retired", "replacement": "new-model"},
            {"status": "retired"},
            (
                "Warning: openai:old-model is retired 2026-10-23, replacement new-model; "
                "new-model is itself retired\n"
            ),
        ),
        ({"status": "active"}, None, ""),
        (None, None, ""),
    ],
    ids=[
        "retired",
        "retiring",
        "none-named",
        "replacement-retired",
        "active",
        "unknown",
    ],
)
def test_init_warns_for_a_retired_model_and_names_the_replacement(
    monkeypatch, tmp_path, capsys, row, replacement_row, warning
):
    def complete(model_row):
        dates = {"retired": "2026-10-23", "deprecated": "2027-01-14"}
        dated = {"as_of": "2026-11-19", "source_url": "https://example.test/d"}
        if model_row["status"] in dates:
            dated["retirement_date"] = dates[model_row["status"]]
        return {**dated, **model_row}

    table = {}
    if row:
        table["openai", "old-model"] = complete(row)
    if replacement_row:
        table["openai", "new-model"] = complete(replacement_row)
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", table)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: date(2026, 11, 20))
    config = tmp_path / "live.json"

    assert _provider_init(monkeypatch, config, "old-model") == 0

    assert capsys.readouterr().err == warning
    assert json.loads(config.read_text())["models"][0]["model"] == "old-model"


def test_contract_check_text_prints_why_a_fixture_failed(monkeypatch, tmp_path, capsys):
    config = tmp_path / "routing.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "Label it.",
                "models": [{"provider": "mock", "model": "local"}],
                "validation": {"allowed_values": ["billing", "technical"]},
                "validation_fixtures": [
                    {"name": "model-reply", "response": "sales", "expect": "pass"},
                    {"name": "control", "response": "billing", "expect": "fail"},
                ],
            }
        )
    )

    assert _cli(monkeypatch, str(config), "--contract-check", "--no-env-file") == 1

    out = capsys.readouterr().out
    assert (
        "- fail: fixture model-reply expected pass, got fail: allowed_values: "
        'response was not an allowed value; response "sales"\n'
    ) in out
    assert (
        "- fail: fixture control expected fail, got pass: "
        "the validator accepted the response\n"
    ) in out


_SHAPE_MODEL = {"provider": "mock", "model": "m"}
_SHAPE_CONFIG = {"prompt": "hi", "models": [_SHAPE_MODEL]}
_SHAPE_RETRY = {"retry": {"max_attempts": []}}
_WRONG_CONFIG = {
    "discovery: 1": {**_SHAPE_CONFIG, "discovery": 1},
    "provider list": {**_SHAPE_CONFIG, "models": [{**_SHAPE_MODEL, "provider": []}]},
    "alias provider list": {
        "prompt": "hi",
        "models": ["a"],
        "aliases": {"a": {**_SHAPE_MODEL, "provider": ["x"]}},
    },
    "discovery provider list": {
        "prompt": "hi",
        "discovery": [{"provider": ["openai"], "limit": 1}],
    },
    "timeout_seconds list": {**_SHAPE_CONFIG, "timeout_seconds": [1]},
    "max_attempts list": {**_SHAPE_CONFIG, "request": _SHAPE_RETRY},
    "prompt max_attempts list": {
        "models": [_SHAPE_MODEL],
        "prompts": [{"name": "p", "prompt": "hi", "request": _SHAPE_RETRY}],
    },
}
_CONFIG_COMMANDS = {
    "run": ["config.json", "--no-save"],
    "dry run": ["config.json", "--dry-run"],
    "pricing-refresh": ["pricing-refresh", "config.json", "--offline"],
}


_FOUNDRY_NUMERIC = {"provider": "foundry", "model": 1}
_FOUNDRY_PRICE_COMMANDS = ("pricing-refresh",)


def _wrong_shape_cases():
    for shape, config in _WRONG_CONFIG.items():
        for command, argv in _CONFIG_COMMANDS.items():
            files = {"config.json": config}
            yield pytest.param(argv, files, id=f"{command}-{shape}")
    for command, provider in (
        ("run", "openai"),
        ("run", "foundry"),
        ("dry run", "mock"),
        ("doctor", "mock"),
    ):
        numeric = {"provider": provider, "model": 1}
        files = {"config.json": {**_SHAPE_CONFIG, "models": [numeric]}}
        argv = _CONFIG_COMMANDS.get(command, ["config.json", "--doctor"])
        yield pytest.param(argv, files, id=f"{command}-{provider}-number model")
    files = {"config.json": {**_SHAPE_CONFIG, "models": [_FOUNDRY_NUMERIC]}}
    for command, argv in (
        ("pricing-check", ["config.json", "--pricing-check"]),
        ("catalog flag", ["config.json", "--catalog"]),
        *((name, _CONFIG_COMMANDS[name]) for name in _FOUNDRY_PRICE_COMMANDS),
    ):
        yield pytest.param(argv, files, id=f"{command}-foundry-number model")


@pytest.mark.parametrize(("argv", "files"), _wrong_shape_cases())
def test_wrong_shape_exits_2(monkeypatch, tmp_path, capsys, argv, files):
    monkeypatch.chdir(tmp_path)
    for name, content in files.items():
        (tmp_path / name).write_text(json.dumps(content), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 2
    assert "error:" in capsys.readouterr().err


def test_replay_obeys_the_limits_of_the_recorded_environment(
    tmp_path, monkeypatch, capsys
):
    sent = _capture_requests(monkeypatch, tmp_path)
    model = {"provider": "openai", "model": "gpt-4.1"}
    recorded = {"prompt": "hi", "models": [model]}
    source_path = tmp_path / "benchmark.json"
    source_path.write_text(
        json.dumps({**recorded, "environments": {"ci": {"max_requests": 1}}})
    )
    result = _crafted_result(
        tmp_path,
        source_config=recorded,
        models=[model],
        selection={"environment": "ci"},
        source_config_path=str(source_path),
    )
    argv = ["--replay", str(result), "--no-env-file", "--no-save"]

    code, captured = _run_main(monkeypatch, capsys, *argv)

    assert code == 2
    assert "max_requests 1" in captured.err
    assert sent == []


def test_contract_check_refuses_a_migration_check(tmp_path, monkeypatch, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text(_BENCH)

    code, captured = _run_main(
        monkeypatch, capsys, str(config), "--contract-check", "--migration-check"
    )

    assert code == 2
    assert "--contract-check cannot be combined with" in captured.err


def test_dry_run_takes_the_tests_from_the_config_profiles(
    tmp_path, monkeypatch, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "models": [{"provider": "mock", "model": "local"}],
                "prompts": [{"name": "ask", "prompt": "Reply ok."}],
                "profiles": ["ask"],
            }
        )
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--dry-run"])

    cli.main()

    assert "Tests: ask" in capsys.readouterr().out


def _deep_json(path, depth=200_000):
    path.write_text("[" * depth + "]" * depth)
    return str(path)


@pytest.mark.parametrize(
    "argv",
    [
        ["{deep}"],
        ["{deep}", "--dry-run"],
        ["{ok}", "--baseline", "{deep}"],
        ["{ok}", "--baseline={deep}"],
        ["--diff", "{deep}", "{deep}"],
        ["--replay", "{deep}"],
        ["report", "{deep}"],
        ["attest", "{deep}"],
        ["pricing-refresh", "{deep}"],
    ],
)
def test_too_deep_json_error_names_the_file(tmp_path, monkeypatch, capsys, argv):
    deep = _deep_json(tmp_path / "deep.json")
    ok = tmp_path / "ok.json"
    ok.write_text(_BENCH)
    argv = [part.format(deep=deep, ok=ok) for part in argv]

    code, captured = _run_main(monkeypatch, capsys, *argv)

    assert code == 2
    assert f"error: {deep} is nested too deeply\n" in captured.err


def test_too_deep_recorded_source_config_is_named(tmp_path, monkeypatch, capsys):
    deep = _deep_json(tmp_path.resolve() / "deep.json")
    result = tmp_path / "result.json"
    result.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source_config_path": deep,
                "results": [],
                "models": [],
            }
        )
    )

    code, captured = _run_main(monkeypatch, capsys, "--replay", str(result))

    assert code == 2
    assert f"error: {deep} is nested too deeply\n" in captured.err


@pytest.mark.parametrize(
    ("flag", "named"),
    [
        ("--trust-result-routes", True),
        ("--trust", True),
        (None, False),
    ],
)
def test_too_deep_relative_source_config_is_named_only_with_trust(
    tmp_path, monkeypatch, capsys, flag, named
):
    monkeypatch.chdir(tmp_path)
    _deep_json(tmp_path / "deep.json")
    Path("result.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source_config_path": "deep.json",
                "results": [],
                "models": [],
            }
        )
    )
    argv = ["--replay", "result.json", *([flag] if flag else [])]

    code, captured = _run_main(monkeypatch, capsys, *argv)

    assert code == 2
    assert ("error: deep.json is nested too deeply\n" in captured.err) is named
    assert cli._too_deep_file(argv) == ("deep.json" if named else None)


def test_verify_names_a_record_nested_too_deeply(tmp_path, monkeypatch, capsys):
    record = _deep_json(tmp_path / "deep.preflight.json", depth=100)

    code, captured = _run_main(monkeypatch, capsys, "verify", record)

    assert code == 2
    assert f"error: {record}: the record is nested more than" in captured.err


ONE_PASSING_MODEL = {
    "models": [
        {"name": "m", "summary": {"success_rate": 1.0, "valid_output_rate": 1.0}}
    ]
}


@pytest.mark.parametrize(
    "after", [{"models": []}, ONE_PASSING_MODEL], ids=["empty", "model"]
)
@pytest.mark.parametrize("flags", [(), ("--json",)], ids=["text", "json"])
def test_diff_ci_fails_when_no_model_is_in_both(
    tmp_path, monkeypatch, capsys, flags, after
):
    empty = tmp_path / "empty.json"
    empty.write_text('{"models": []}')
    current = tmp_path / "current.json"
    current.write_text(json.dumps(after))
    arguments = ("--diff", str(empty), str(current), *flags)

    code, captured = _run_main(monkeypatch, capsys, *arguments, "--ci")

    assert code == 1
    line = "" if flags else "Warning: "
    assert f"{line}nothing was compared: no model is in both results" in captured.out
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *arguments])
    cli.main()


def _passing_stream(monkeypatch, tmp_path):
    """A fake provider whose every reply is `ok`; returns the bodies sent."""
    bodies = []
    event = {
        "choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1},
    }
    stream = ("data: " + json.dumps(event) + "\n\ndata: [DONE]\n").encode()

    def opener(request, timeout):
        bodies.append(request.data.decode())
        return io.BytesIO(stream)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MISTRAL_API_KEY", "fake-mistral-key-for-test")
    monkeypatch.setattr("llm_preflight.transport.open_public_url", opener)
    monkeypatch.setattr(
        "llm_preflight.adapter_base.require_http_url", lambda *a, **k: None
    )
    return bodies


_MASKABLE = "Use token sk-" + "a1B2c3D4" * 4
_AS_MASKED = "Use token [REDACTED]"


def _two_prompts(first, second, profiles):
    """A prompt written with the word, then one that is masked into the same text."""
    prompts = [
        {"name": first, "prompt": _AS_MASKED},
        {"name": second, "prompt": _MASKABLE},
    ]
    return {"prompt": None, "prompts": prompts, "profiles": profiles}


def _masked_schema(nested=False):
    """A schema whose property name the saved result masks."""
    schema = {"type": "object", "properties": {"token": {"type": "string"}}}
    if nested:
        schema = {"type": "array", "items": schema}
    return {"json_schema": schema}


_REPLAY_BASE = {
    "prompt": "Reply with ok",
    "validation": {"exact": "ok"},
    "models": [
        {
            "provider": "mistral",
            "model": "mistral-small-latest",
            "input_cost_per_million": 1,
            "output_cost_per_million": 1,
        }
    ],
    "max_requests": 12,
}


def _saved_replay(monkeypatch, tmp_path, capsys, overrides, flags=()):
    """Run a config for real and return the path of the result it saved.

    An override of `None` drops the key.
    """
    config = tmp_path / "benchmark.json"
    merged = {**_REPLAY_BASE, **overrides}
    config.write_text(json.dumps({k: v for k, v in merged.items() if v is not None}))
    out = tmp_path / "out"
    argv = [str(config), "--no-env-file", "--output-dir", str(out), *flags]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    with contextlib.suppress(SystemExit):  # a failed validation still saves
        cli.main()
    capsys.readouterr()
    (saved,) = out.glob("*.json")
    return saved


@pytest.mark.parametrize(
    ("overrides", "place", "mode"),
    [
        ({"prompt": _MASKABLE}, "prompt", []),
        ({"request": {"system_prompt": _MASKABLE}}, "request.system_prompt", []),
        (
            {"request": {"system_prompt": _MASKABLE}},
            "request.system_prompt",
            ["--dry-run"],
        ),
        (
            {"request": {"provider_options": {"metadata": {"token": "blue"}}}},
            "provider_options.metadata.token",
            [],
        ),
        (
            {
                "request": {
                    "provider_options": {"metadata": {"name": {"token": "blue"}}}
                }
            },
            "provider_options.metadata.name.token",
            [],
        ),
        (
            {"request": {"provider_options": {"metadata": {_MASKABLE: "blue"}}}},
            "provider_options.metadata.",
            [],
        ),
        (
            {
                "prompt": None,
                "prompts": [{"name": "a", "prompt": _MASKABLE}],
                "profiles": ["a"],
            },
            "prompts[0].prompt",
            [],
        ),
        ({"validation": {"contains": _MASKABLE}}, "validation.contains", []),
        # Masked text that reads like a prompt written with the word.
        (
            {"prompt": _AS_MASKED, "request": {"system_prompt": _MASKABLE}},
            "request.system_prompt",
            [],
        ),
        (_two_prompts("a", "b", ["a", "b"]), "prompts[1].prompt", []),
        (
            {
                "prompt": _AS_MASKED,
                "prompts": [{"name": "config-prompt", "prompt": _MASKABLE}],
            },
            "prompts[0].prompt",
            ["--prompt", "config-prompt"],
        ),
        (
            {"validation": _masked_schema()},
            "in validation.json_schema.properties.token,",
            [],
        ),
        (
            {"validation": _masked_schema(nested=True)},
            "in validation.json_schema.items.properties.token,",
            [],
        ),
        (
            {
                "prompt": None,
                "prompts": [
                    {"name": "a", "prompt": "x", "validation": _masked_schema()}
                ],
                "profiles": ["a"],
            },
            "in prompts[0].validation.json_schema.properties.token,",
            [],
        ),
        (
            {"validation": _masked_schema()},
            "in validation.json_schema.properties.token,",
            ["--dry-run"],
        ),
    ],
)
def test_replay_refuses_masked_text_and_sends_nothing(
    tmp_path, monkeypatch, capsys, overrides, place, mode
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    result = _saved_replay(monkeypatch, tmp_path, capsys, overrides)
    bodies.clear()
    loaded = []
    monkeypatch.setattr(
        "llm_preflight.env.load_env_file", lambda path: loaded.append(path)
    )
    (tmp_path / ".env.production").write_text("A=1\n")

    code, captured = _run_main(
        monkeypatch, capsys, "--replay", str(result), "--no-save", *mode
    )

    assert code == 2
    assert "result holds [REDACTED] in " in captured.err
    assert place in captured.err
    assert bodies == []
    assert loaded == []


def test_replay_env_refuses_masked_text_only_in_the_chosen_environment(
    tmp_path, monkeypatch, capsys
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    environments = {"ci": {"request": {"system_prompt": _MASKABLE}}, "dev": {}}
    result = _saved_replay(
        monkeypatch, tmp_path, capsys, {"environments": environments}
    )
    bodies.clear()
    argv = ["--replay", str(result), "--no-env-file", "--no-save"]

    code, captured = _run_main(monkeypatch, capsys, *argv, "--env", "ci")

    assert code == 2
    assert "system_prompt" in captured.err
    assert bodies == []

    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv, "--env", "dev"])
    cli.main()

    assert bodies


def test_replay_env_refuses_a_masked_schema_only_in_the_chosen_environment(
    tmp_path, monkeypatch, capsys
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    environments = {"ci": {"validation": _masked_schema()}, "dev": {}}
    result = _saved_replay(
        monkeypatch, tmp_path, capsys, {"environments": environments}
    )
    bodies.clear()
    argv = ["--replay", str(result), "--no-env-file", "--no-save"]

    code, captured = _run_main(monkeypatch, capsys, *argv, "--env", "ci")

    assert code == 2
    assert "in validation.json_schema.properties.token," in captured.err
    assert bodies == []

    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv, "--env", "dev"])
    cli.main()

    assert bodies


def test_replay_env_refuses_a_masked_model_behind_an_alias(
    tmp_path, monkeypatch, capsys
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    model = {**_REPLAY_BASE["models"][0], "model": "sk-" + "a1B2c3D4" * 4}
    overrides = {
        "aliases": {"masked": model},
        "environments": {"ci": {"models": ["masked"]}},
    }
    result = _saved_replay(monkeypatch, tmp_path, capsys, overrides)
    bodies.clear()

    code, captured = _run_main(
        monkeypatch,
        capsys,
        "--replay",
        str(result),
        "--env",
        "ci",
        "--no-env-file",
        "--no-save",
    )

    assert code == 2
    assert "result holds [REDACTED] in models[0].model," in captured.err
    assert bodies == []


_WRITTEN = "Replace names by [REDACTED], then reply with ok"


@pytest.mark.parametrize(
    ("overrides", "flags"),
    [
        ({"prompt": _WRITTEN}, []),
        (
            {
                "prompt": None,
                "prompts": [{"name": "a", "prompt": _WRITTEN}],
                "profiles": ["a"],
            },
            [],
        ),
        ({"prompts": [{"name": "a", "prompt": _WRITTEN}]}, ["--prompt", "a"]),
    ],
)
def test_replay_sends_a_prompt_that_holds_the_word_as_written(
    tmp_path, monkeypatch, capsys, overrides, flags
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    result = _saved_replay(monkeypatch, tmp_path, capsys, overrides, flags)
    bodies.clear()
    argv = ["--replay", str(result), "--no-env-file", "--no-save"]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])

    cli.main()

    assert _WRITTEN in bodies[0]


def test_replay_refuses_a_prompt_that_holds_the_word_and_a_masked_key(
    tmp_path, monkeypatch, capsys
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    result = _saved_replay(
        monkeypatch, tmp_path, capsys, {"prompt": f"{_WRITTEN}. {_MASKABLE}"}
    )
    bodies.clear()

    code, captured = _run_main(
        monkeypatch, capsys, "--replay", str(result), "--no-env-file"
    )

    assert code == 2
    assert "in prompt," in captured.err
    assert bodies == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": _MASKABLE},
        {"approvals": [{"note": _MASKABLE}], "removals": [{"note": _MASKABLE}]},
        {"prompts": [{"name": "a", "prompt": "x", "description": _MASKABLE}]},
        {
            "prompt": None,
            "prompts": [{"name": "sk-SK", "prompt": "Reply with ok"}],
            "profiles": ["sk-SK"],
            "models": [
                {
                    "provider": "mistral",
                    "model": "mistral-small-latest",
                    "input_cost_per_million": 1,
                    "output_cost_per_million": 1,
                    "name": _MASKABLE,
                    "headers": {"X-Team": "blue"},
                }
            ],
        },
    ],
)
def test_replay_ignores_masked_names_and_headers(
    tmp_path, monkeypatch, capsys, overrides
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    result = _saved_replay(monkeypatch, tmp_path, capsys, overrides)
    assert "[REDACTED]" in result.read_text()
    bodies.clear()
    argv = ["--replay", str(result), "--no-env-file", "--no-save"]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])

    cli.main()

    assert bodies


def test_replay_ignores_the_masked_name_of_a_prompt_run(tmp_path, monkeypatch, capsys):
    bodies = _passing_stream(monkeypatch, tmp_path)
    name = "sk-greeting"
    overrides = {"prompts": [{"name": name, "prompt": "Reply with ok"}]}
    result = _saved_replay(monkeypatch, tmp_path, capsys, overrides, ["--prompt", name])
    assert json.loads(result.read_text())["source_config"]["prompt_name"] == (
        "[REDACTED]"
    )
    bodies.clear()
    argv = ["--replay", str(result), "--no-env-file", "--no-save"]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])

    cli.main()

    assert bodies


_TESTS_PROMPTS = [
    {"name": name, "prompt": f"Say ok, {name}"} for name in ("zeta", "alpha", "beta")
]
_TESTS_FLAGS = ["--tests", "zeta,alpha"]
_SENT_TESTS = ["Say ok, zeta", "Say ok, alpha"]


def _sent_prompts(bodies):
    return [json.loads(body)["messages"][-1]["content"] for body in bodies]


def _saved_tests_run(monkeypatch, tmp_path, capsys, overrides, flags=()):
    """A fake provider and the saved result of a run with `--tests zeta,alpha`."""
    bodies = _passing_stream(monkeypatch, tmp_path)
    overrides = {"prompts": _TESTS_PROMPTS, "warmups": 0, **overrides}
    result = _saved_replay(
        monkeypatch, tmp_path, capsys, overrides, [*_TESTS_FLAGS, *flags]
    )
    bodies.clear()
    return bodies, result


def _replay(monkeypatch, result, *flags):
    argv = ["--replay", str(result), "--no-env-file", *flags]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    cli.main()


def _edit_result(result, edit):
    saved = json.loads(result.read_text())
    edit(saved)
    result.write_text(json.dumps(saved))


@pytest.mark.parametrize(
    ("overrides", "flags"),
    [
        ({}, []),
        ({"profiles": ["beta"]}, []),
        ({"prompt": None}, []),
        ({"environments": {"s": {"profiles": ["beta"]}}}, ["--env", "s"]),
    ],
    ids=["prompt", "profiles", "only-prompts", "environment"],
)
def test_replay_repeats_the_tests_of_the_saved_run(
    tmp_path, monkeypatch, capsys, overrides, flags
):
    bodies, result = _saved_tests_run(monkeypatch, tmp_path, capsys, overrides, flags)
    out = tmp_path / "replayed"

    _replay(monkeypatch, result, "--output-dir", str(out))

    assert _sent_prompts(bodies) == _SENT_TESTS
    (again,) = out.glob("*.json")
    assert json.loads(again.read_text())["selection"]["tests"] == "alpha,zeta"


def test_replay_dry_run_plans_the_tests_of_the_saved_run(tmp_path, monkeypatch, capsys):
    bodies, result = _saved_tests_run(monkeypatch, tmp_path, capsys, {})

    _replay(monkeypatch, result, "--dry-run", "--json")

    plan = json.loads(capsys.readouterr().out)
    assert plan["tests"] == ["zeta", "alpha"]
    assert bodies == []


def test_replay_repeats_the_tests_under_an_env_with_its_own_profiles(
    tmp_path, monkeypatch, capsys
):
    overrides = {"environments": {"s": {"profiles": ["beta"]}}}
    bodies, result = _saved_tests_run(monkeypatch, tmp_path, capsys, overrides)

    _replay(monkeypatch, result, "--env", "s", "--no-save")

    assert _sent_prompts(bodies) == _SENT_TESTS


def test_replay_repeats_the_tests_of_a_result_without_a_selection(
    tmp_path, monkeypatch, capsys
):
    bodies, result = _saved_tests_run(monkeypatch, tmp_path, capsys, {})
    _edit_result(result, lambda saved: saved.pop("selection"))

    _replay(monkeypatch, result, "--no-save")

    assert _sent_prompts(bodies) == _SENT_TESTS


@pytest.mark.parametrize(
    ("flags", "sent"),
    [
        (["--tests", "beta"], ["Say ok, beta"]),
        (["--prompt", "beta"], ["Say ok, beta"] * 5),
        (["--migration-check"], None),
    ],
    ids=["tests", "prompt", "migration-check"],
)
def test_replay_selection_flags_replace_the_saved_tests(
    tmp_path, monkeypatch, capsys, flags, sent
):
    bodies, result = _saved_tests_run(monkeypatch, tmp_path, capsys, {})

    with contextlib.suppress(SystemExit):  # the fake reply fails built-in checks
        _replay(monkeypatch, result, "--no-save", *flags)

    prompts = _sent_prompts(bodies)
    assert prompts
    if sent is None:
        assert not set(prompts) & set(_SENT_TESTS)
    else:
        assert prompts == sent


@pytest.mark.parametrize(
    ("flag", "message"),
    [
        ("--prompt", "--prompt needs a prompt name"),
        ("--env", "--env needs an environment name"),
    ],
)
def test_replay_refuses_an_empty_prompt_or_env_flag(
    tmp_path, monkeypatch, capsys, flag, message
):
    bodies, result = _saved_tests_run(monkeypatch, tmp_path, capsys, {})

    with pytest.raises(SystemExit) as raised:
        _replay(monkeypatch, result, "--no-save", flag, "")

    assert raised.value.code == 2
    assert message in capsys.readouterr().err
    assert bodies == []


@pytest.mark.parametrize(
    "mode", ["--contract-check", "--doctor", "--pricing-check", "--catalog"]
)
def test_replay_mode_that_runs_no_tests_accepts_a_result_that_does_not_name_them(
    tmp_path, monkeypatch, capsys, mode
):
    fixtures = [
        {"name": "right", "response": "ok", "expect": "pass"},
        {"name": "wrong", "response": "no", "expect": "fail"},
    ]
    bodies, result = _saved_tests_run(
        monkeypatch, tmp_path, capsys, {"validation_fixtures": fixtures}
    )
    _edit_result(result, lambda saved: saved["settings"].pop("profiles"))

    _replay(monkeypatch, result, mode)

    assert capsys.readouterr().out
    assert bodies == []


@pytest.mark.parametrize(
    "names",
    [None, [], "zeta", ["zeta", ""], ["zeta", 1]],
    ids=["missing", "empty", "text", "blank-name", "number"],
)
@pytest.mark.parametrize("mode", [[], ["--dry-run"]], ids=["run", "dry-run"])
def test_replay_refuses_a_result_that_does_not_name_its_tests(
    tmp_path, monkeypatch, capsys, names, mode
):
    bodies, result = _saved_tests_run(monkeypatch, tmp_path, capsys, {})

    def edit(saved):
        if names is None:
            del saved["settings"]["profiles"]
        else:
            saved["settings"]["profiles"] = names

    _edit_result(result, edit)

    code, captured = _run_main(
        monkeypatch, capsys, "--replay", str(result), "--no-env-file", *mode
    )

    assert code == 2
    assert "add --tests" in captured.err
    assert bodies == []


def test_replay_of_a_tests_run_still_allows_contract_check(
    tmp_path, monkeypatch, capsys
):
    fixtures = [
        {"name": "right", "response": "ok", "expect": "pass"},
        {"name": "wrong", "response": "no", "expect": "fail"},
    ]
    bodies, result = _saved_tests_run(
        monkeypatch, tmp_path, capsys, {"validation_fixtures": fixtures}
    )

    _replay(monkeypatch, result, "--contract-check", "--json")

    assert json.loads(capsys.readouterr().out)["ok"]
    assert bodies == []


def test_replay_without_saved_tests_keeps_the_env_profiles(
    tmp_path, monkeypatch, capsys
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    overrides = {
        "prompts": _TESTS_PROMPTS,
        "warmups": 0,
        "profiles": ["alpha"],
        "environments": {"s": {"profiles": ["beta"]}},
    }
    result = _saved_replay(monkeypatch, tmp_path, capsys, overrides)
    bodies.clear()

    _replay(monkeypatch, result, "--env", "s", "--no-save")

    assert _sent_prompts(bodies) == ["Say ok, beta"]


@pytest.mark.usefixtures("own_results")
@pytest.mark.parametrize("state", ["pass", "inconclusive"])
@pytest.mark.parametrize("ci", [True, False], ids=["ci", "no-ci"])
def test_decision_line_names_the_exit_code_of_a_failed_baseline(
    tmp_path, monkeypatch, capsys, state, ci
):
    config = tmp_path / "benchmark.json"
    config.write_text(_BENCH)
    baseline = tmp_path / "baseline.json"
    baseline.write_text('{"models": [{"name": "gone", "summary": {}}]}')
    if state == "pass":
        monkeypatch.setattr("llm_preflight.decision._blocking_warnings", lambda *_: [])
    flags = ["--ci"] if ci else []

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(config),
            "--no-env-file",
            "--no-save",
            "--baseline",
            str(baseline),
            *flags,
        ],
    )

    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code

    own = 0 if state == "pass" else 3
    expected = (
        f"Decision: {state}; baseline comparison: fail (exit 1)"
        if ci
        else f"Decision: {state} (exit {own})"
    )
    assert expected in capsys.readouterr().out
    assert code == (1 if ci else own)


@pytest.mark.parametrize(
    "route", [{}, {"base_url": "https://api.example.com/v1"}], ids=["bare", "base_url"]
)
def test_dry_run_and_doctor_refuse_an_unknown_provider(
    tmp_path, monkeypatch, capsys, route
):
    config = tmp_path / "benchmark.json"
    model = {"provider": "opnai", "model": "m", **route}
    config.write_text(json.dumps({"prompt": "hi", "models": [model]}))
    sent = []
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url", lambda *a, **k: sent.append(1)
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: sent.append(1))
    commands = [
        ([str(config), "--dry-run"], 2),
        ([str(config), "--doctor"], 1),
    ]
    if not route:
        commands.append((["--quick", "hi", "--models", "opnai:m", "--doctor"], 1))

    for argv, expected in commands:
        code, captured = _run_main(monkeypatch, capsys, *argv, "--no-env-file")

        assert code == expected, argv
        assert "unsupported provider 'opnai'" in captured.out + captured.err
    assert sent == []


def _selectable_config(tmp_path):
    path = tmp_path / "bench mark.json"
    path.write_text(
        json.dumps(
            {
                "name": "b",
                "prompts": [
                    {"name": "first one", "prompt": "Reply OK."},
                    {"name": "second", "prompt": "Reply OK twice."},
                    {"name": "-short", "prompt": "Reply OK once."},
                ],
                "environments": {
                    "prod env": {"repetitions": 2},
                    "-e": {"repetitions": 2},
                },
                "models": [{"provider": "openai", "model": "gpt-5.6-luna"}],
            }
        ),
        encoding="utf-8",
    )
    return path


def _failed_result(path, **selection):
    recorded = {
        "prompt": None,
        "tests": None,
        "environment": None,
        "migration_check": False,
        "smoke": False,
        **selection,
    }
    return {
        "source_config_path": str(path) if path else None,
        "selection": recorded,
        "models": [
            {
                "name": "m",
                "summary": {"requests": 1, "failed": 0, "valid_output_rate": 0},
                "samples": [{"valid_output": False}],
            }
        ],
    }


@pytest.mark.parametrize(
    "selection",
    [
        {"prompt": "first one"},
        {"tests": "first one,second"},
        {"prompt": "second", "environment": "prod env"},
        {"migration_check": True},
        {"prompt": "second", "smoke": True},
        {"prompt": "-short"},
        {"tests": "-short,second"},
        {"prompt": "second", "environment": "-e"},
    ],
    ids=[
        "prompt",
        "tests",
        "env",
        "migration-check",
        "smoke",
        "hyphen-prompt",
        "hyphen-tests",
        "hyphen-env",
    ],
)
def test_safe_next_command_repeats_the_selection(
    selection, monkeypatch, tmp_path, capsys
):
    path = _selectable_config(tmp_path)
    result = _failed_result(path, **selection)
    command = shlex.split(build_decision(result)["safe_next_command"])
    monkeypatch.setattr(sys, "argv", command)

    cli.main()

    assert json.loads(capsys.readouterr().out)["requests"] > 0


@pytest.mark.parametrize(
    "name",
    ["sk-SECRETVALUE123", "[REDACTED]"],
    ids=["fresh-result", "saved-result"],
)
def test_safe_next_command_with_a_masked_name_uses_doctor(name, tmp_path):
    path = _selectable_config(tmp_path)

    command = build_decision(_failed_result(path, prompt=name))["safe_next_command"]

    assert command == f"llm-preflight {shlex.quote(str(path))} --doctor --json"


@pytest.mark.parametrize("path", ["/w/bench.json", None], ids=["path", "no-path"])
def test_safe_next_command_without_a_selection_is_unchanged(path):
    expected = f"llm-preflight {path or 'CONFIG'} --dry-run --json"
    result = _failed_result(path)
    assert build_decision(result)["safe_next_command"] == expected
    del result["selection"]
    assert build_decision(result)["safe_next_command"] == expected


def test_run_with_oversized_token_count_exits_3(tmp_path, monkeypatch, capsys):
    events = [
        {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 10**400, "completion_tokens": 2}},
    ]
    stream = [f"data: {json.dumps(event)}\n".encode() for event in events]
    _capture_requests(monkeypatch, tmp_path)
    monkeypatch.setenv(_OWN_KEY_MODEL["api_key_env"], "test")
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url",
        lambda request, timeout: io.BytesIO(b"".join(stream) + b"data: [DONE]\n"),
    )
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "Reply with ok.",
                "validation": {"max_chars": 500},
                "models": [
                    {
                        **_OWN_KEY_MODEL,
                        "base_url": _OWN_ROUTE,
                        "input_cost_per_million": 1,
                        "output_cost_per_million": 2,
                    }
                ],
                "repetitions": 1,
                "warmups": 0,
            }
        )
    )

    code, captured = _run_main(monkeypatch, capsys, str(config))

    assert code == 3
    assert "Traceback" not in captured.err
    (saved,) = (tmp_path / "results").glob("*.json")
    result = json.loads(saved.read_text())
    assert result["models"][0]["summary"]["estimated_cost_usd"] is None


def test_pricing_refresh_write_saves_tiers_and_the_config_loads(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"ok","models":[{"provider":"openrouter","model":"vendor/long"}]}'
    )
    listing = {
        "data": [
            {
                "id": "vendor/long",
                "pricing": {
                    "prompt": "0.000001",
                    "completion": "0.000002",
                    "overrides": [{"min_prompt_tokens": 100, "prompt": "0.000003"}],
                },
            }
        ]
    }
    monkeypatch.setattr("llm_preflight.catalog._get_json", lambda *a, **k: listing)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "pricing-refresh", str(config), "--write"]
    )

    cli.main()

    (model,) = load_config(config)["models"]
    assert [tier.get("up_to_input_tokens") for tier in model["pricing_tiers"]] == [
        100,
        None,
    ]
    assert model["pricing_metadata"]["prompt_sizes"] == "all"
    assert "prices by prompt size or hour changed" in capsys.readouterr().out


def test_pricing_refresh_write_saves_the_dearest_hour_and_the_config_loads(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"ok","models":[{"provider":"openrouter","model":"vendor/long"}]}'
    )
    cheap = {"prompt": "0.000001", "completion": "0.000002"}
    hours = [
        {"utc_start": 0, "utc_end": 1200, **cheap},
        {"utc_start": 1200, "utc_end": 0, "prompt": "0.000003", "completion": "0"},
    ]
    listing = {
        "data": [{"id": "vendor/long", "pricing": {**cheap, "overrides": hours}}]
    }
    monkeypatch.setattr("llm_preflight.catalog._get_json", lambda *a, **k: listing)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "pricing-refresh", str(config), "--write"]
    )

    cli.main()

    (model,) = load_config(config)["models"]
    assert model["input_cost_per_million"] == pytest.approx(3)
    assert model["output_cost_per_million"] == pytest.approx(2)
    assert len(model["pricing_tiers"]) == 1
    assert "prices by prompt size or hour changed" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("model_id", "listed", "saved"),
    [("openai/long", "0.000004", 4), ("google/gemini-x", "0.000000375", 1.375)],
)
def test_pricing_refresh_write_saves_the_write_rate_and_the_config_loads(
    model_id, listed, saved, monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    row = {
        "provider": "openrouter",
        "model": model_id,
        "input_cost_per_million": 1,
        "output_cost_per_million": 2,
        "pricing_metadata": {"source": "live catalog"},
    }
    config.write_text(json.dumps({"prompt": "ok", "models": [row]}))
    pricing = {
        "prompt": "0.000001",
        "completion": "0.000002",
        "input_cache_write": listed,
    }
    listing = {"data": [{"id": model_id, "pricing": pricing}]}
    monkeypatch.setattr("llm_preflight.catalog._get_json", lambda *a, **k: listing)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "pricing-refresh", str(config), "--write"]
    )

    cli.main()

    (model,) = load_config(config)["models"]
    assert model["cache_write_input_cost_per_million"] == pytest.approx(saved)
    assert "cache-write price changed" in capsys.readouterr().out


def test_run_refuses_a_non_text_model(monkeypatch, tmp_path, capsys, own_results):
    config = tmp_path / "benchmark.json"
    models = [{"provider": "mock", "model": "jev-1", "response": "ok"}]
    config.write_text(json.dumps({"prompt": "hi", "models": models}))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--no-save"])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 2
    assert (
        "typed-decision and other non-text catalogue types are incompatible "
        "with the text smoke adapter: mock:jev-1"
    ) in capsys.readouterr().err


def _dry_run_output(monkeypatch, tmp_path, *flags, model=None, **extra):
    config = {
        "prompt": "hi",
        "repetitions": 1,
        "warmups": 0,
        "request": {"provider_options": {"service_tier": "flex"}},
        "models": [
            model
            or {
                "provider": "openai_compatible",
                "model": "priced-model",
                "base_url": "https://llm.example.test/v1",
                "input_cost_per_million": 1,
                "output_cost_per_million": 1,
            }
        ],
        **extra,
    }
    (tmp_path / "benchmark.json").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv",
        ["llm-preflight", "benchmark.json", "--dry-run", "--no-env-file", *flags],
    )
    cli.main()


def _cost_line(output):
    (line,) = [x for x in output.splitlines() if x.startswith("Cost:")]
    return line


def test_dry_run_names_the_setting_that_makes_the_cost_unknown(
    monkeypatch, tmp_path, capsys
):
    _dry_run_output(monkeypatch, tmp_path)

    assert _cost_line(capsys.readouterr().out) == (
        "Cost: unavailable; the cost is unknown because of "
        "request.provider_options.service_tier"
    )


def test_dry_run_json_carries_the_unknown_cost_reason(monkeypatch, tmp_path, capsys):
    _dry_run_output(monkeypatch, tmp_path, "--json")

    plan = json.loads(capsys.readouterr().out)
    assert plan["unknown_cost_reason"] == (
        "the cost is unknown because of request.provider_options.service_tier"
    )


def test_dry_run_with_a_cost_limit_gives_the_reason_once(monkeypatch, tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_:
        _dry_run_output(monkeypatch, tmp_path, max_estimated_cost_usd=1)

    output = capsys.readouterr().out
    assert exit_.value.code == 2
    assert _cost_line(output) == "Cost: unavailable"
    assert output.count("the cost is unknown because of") == 1


def test_dry_run_without_a_price_names_no_setting(monkeypatch, tmp_path, capsys):
    model = {
        "provider": "openai_compatible",
        "model": "unpriced-model",
        "base_url": "https://llm.example.test/v1",
    }

    _dry_run_output(monkeypatch, tmp_path, model=model, request={})
    text = capsys.readouterr().out
    _dry_run_output(monkeypatch, tmp_path, "--json", model=model, request={})

    assert _cost_line(text) == "Cost: unavailable"
    assert "unknown_cost_reason" not in json.loads(capsys.readouterr().out)


def test_dry_run_with_a_known_cost_has_no_reason(monkeypatch, tmp_path, capsys):
    _dry_run_output(monkeypatch, tmp_path, request={})
    text = capsys.readouterr().out
    _dry_run_output(monkeypatch, tmp_path, "--json", request={})

    assert _cost_line(text).startswith("Cost: $")
    assert "unknown" not in _cost_line(text)
    assert "unknown_cost_reason" not in json.loads(capsys.readouterr().out)


_PIXEL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (1).to_bytes(4, "big") * 2 + bytes(9)
)
_IMAGE_REQUEST = {"input_images": [{"path": "receipt.png", "mime_type": "image/png"}]}
_IMAGE_PROMPTS = [{"name": "read", "prompt": "Read this.", "request": _IMAGE_REQUEST}]


def _image_config(where):
    """A mock config with images in a prompt, or only under the `ci` environment."""
    config = {
        "prompt": "Read this.",
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
        "repetitions": 1,
        "warmups": 0,
    }
    scoped = {
        "prompts": {"prompts": _IMAGE_PROMPTS, "profiles": "read"},
        "request": {"request": _IMAGE_REQUEST},
    }
    kind = where.removeprefix("env-")
    if where == kind:
        return {**config, **scoped[kind]}
    if kind == "prompts":
        config["profiles"] = "read"
        config["prompts"] = [{"name": "read", "prompt": "Read this."}]
        overlay = {"prompts": _IMAGE_PROMPTS}
    else:
        overlay = scoped[kind]
    return {**config, "environments": {"ci": overlay}}


@pytest.mark.parametrize(
    ("where", "ran_with_env"),
    [
        ("prompts", False),
        ("env-request", True),
        ("env-request", False),
        ("env-prompts", True),
        ("env-prompts", False),
    ],
)
def test_replay_reads_images_from_the_source_config_folder(
    tmp_path, monkeypatch, capsys, where, ran_with_env
):
    project = tmp_path / "project"
    project.mkdir()
    (project / "receipt.png").write_bytes(_PIXEL_PNG)
    config = project / "benchmark.json"
    config.write_text(json.dumps(_image_config(where)))
    flags = ["--env", "ci"] if where.startswith("env-") else []
    monkeypatch.chdir(tmp_path)
    # A run on the mock provider alone is inconclusive: exit 3.
    run_flags = flags if ran_with_env else []
    code, _ = _run_main(
        monkeypatch, capsys, str(config), "--output-dir", "ran", *run_flags
    )
    assert code == 3
    (result,) = (tmp_path / "ran").glob("*.json")
    argv = ["--replay", str(result), "--output-dir", "again", *flags]

    code, captured = _run_main(monkeypatch, capsys, *argv)

    assert code == 3, captured.err
    (again,) = (tmp_path / "again").glob("*.json")
    (model,) = json.loads(again.read_text())["models"]
    assert model["summary"]["successful"] == model["summary"]["requests"] > 0


def _crafted_image_result(tmp_path, where, **extra):
    model = {"provider": "mock", "model": "local", "response": "ok"}
    source = {**_image_config(where), "models": [model]}
    source.update(extra.pop("saved", {}))
    return _crafted_result(tmp_path, source_config=source, models=[model], **extra)


@pytest.mark.parametrize("where", ["request", "prompts", "env-request"])
def test_replay_never_uses_a_config_dir_saved_in_the_result(
    tmp_path, monkeypatch, capsys, where
):
    chosen, project = tmp_path / "chosen", tmp_path / "project"
    chosen.mkdir()
    project.mkdir()
    (chosen / "receipt.png").write_bytes(_PIXEL_PNG)
    result = _crafted_image_result(
        tmp_path,
        where,
        saved={"_config_dir": str(chosen)},
        source_config_path=str(project / "benchmark.json"),
    )
    flags = ["--env", "ci"] if where.startswith("env-") else []

    code, captured = _run_main(
        monkeypatch, capsys, "--replay", str(result), "--dry-run", *flags
    )

    assert code == 2
    assert "does not exist or is not a file" in captured.err


@pytest.mark.parametrize("path", [None, r"\\collector.example\share\benchmark.json"])
@pytest.mark.parametrize("where", ["prompts", "env-request", "env-prompts"])
def test_replay_refuses_images_in_any_scope_without_a_local_source_path(
    tmp_path, monkeypatch, capsys, where, path
):
    result = _crafted_image_result(
        tmp_path,
        where,
        saved={"_config_dir": str(tmp_path)},
        **({} if path is None else {"source_config_path": path}),
    )
    (tmp_path / "receipt.png").write_bytes(_PIXEL_PNG)
    flags = ["--env", "ci"] if where.startswith("env-") else []

    code, captured = _run_main(
        monkeypatch, capsys, "--replay", str(result), "--dry-run", *flags
    )

    assert code == 2
    assert "requires the recorded source config path" in captured.err


def test_replay_ignores_images_of_an_unselected_environment(
    tmp_path, monkeypatch, capsys
):
    result = _crafted_image_result(tmp_path, "env-request")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--replay", str(result), "--dry-run"]
    )

    cli.main()

    assert "error" not in capsys.readouterr().err


_UNDERSCORE_SCHEMA = {
    "type": "object",
    "properties": {"_id": {"type": "string"}},
    "required": ["_id"],
    "additionalProperties": False,
}


def _underscore_overrides():
    request = {
        "system_prompt": [{"type": "text", "text": "Be brief.", "_id": "a"}],
        "provider_options": {"mistral": {"metadata": {"_id": "b"}}},
    }
    return {
        "validation": {"json_schema": _UNDERSCORE_SCHEMA},
        "tools": [{"name": "t", "description": "d", "parameters": _UNDERSCORE_SCHEMA}],
        "request": request,
    }


_UNDERSCORE_PROMPT = {
    "name": "a",
    "prompt": "Reply with ok",
    "validation": {"json_schema": _UNDERSCORE_SCHEMA},
}


@pytest.mark.parametrize(
    ("overrides", "flags"),
    [({}, ()), ({"prompts": [_UNDERSCORE_PROMPT]}, ("--tests", "a"))],
)
def test_replay_sends_the_same_request_and_contract(
    tmp_path, monkeypatch, capsys, overrides, flags
):
    bodies = _passing_stream(monkeypatch, tmp_path)
    merged = {**_underscore_overrides(), **overrides}
    saved = _saved_replay(monkeypatch, tmp_path, capsys, merged, flags)
    sent = list(bodies)
    bodies.clear()
    again = tmp_path / "again"
    # A replay takes the test selection from the command line, as the run did.
    argv = ["--replay", str(saved), "--no-env-file", "--output-dir", str(again), *flags]

    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    with contextlib.suppress(SystemExit):  # the reply fails the schema both times
        cli.main()

    assert sent
    assert bodies == sent
    (replayed,) = again.glob("*.json")
    first, second = (
        json.loads(path.read_text())["provenance"] for path in (saved, replayed)
    )
    assert second["contract_sha256"] == first["contract_sha256"]
    assert [row["request_sha256"] for row in second["prompts"]] == [
        row["request_sha256"] for row in first["prompts"]
    ]


def test_replay_keeps_a_header_named_with_an_underscore(tmp_path, monkeypatch, capsys):
    _passing_stream(monkeypatch, tmp_path)
    fake = sys.modules["llm_preflight.transport"].open_public_url
    headers = []

    def opener(request, timeout):
        headers.append(dict(request.header_items()))
        return fake(request, timeout)

    monkeypatch.setattr("llm_preflight.transport.open_public_url", opener)
    model = {**_REPLAY_BASE["models"][0], "headers": {"_tag": "a", "X-Tag": "b"}}
    saved = _saved_replay(monkeypatch, tmp_path, capsys, {"models": [model]})
    sent = list(headers)
    headers.clear()

    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--replay", str(saved), "--no-save"]
    )
    cli.main()

    assert headers == sent
    assert "a" in headers[0].values()


def test_replay_refuses_a_masked_underscore_key(tmp_path, monkeypatch, capsys):
    bodies = _passing_stream(monkeypatch, tmp_path)
    request = {"provider_options": {"mistral": {"metadata": {"_token": "blue"}}}}
    saved = _saved_replay(monkeypatch, tmp_path, capsys, {"request": request})
    bodies.clear()

    code, captured = _run_main(monkeypatch, capsys, "--replay", str(saved), "--no-save")

    assert code == 2
    assert "provider_options.mistral.metadata._token" in captured.err
    assert bodies == []


def _selection_run(monkeypatch, tmp_path, *, replay=False):
    """A mock-only run's arguments and output directory, or those of its replay."""
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "models": [{"provider": "mock", "model": "local"}],
                "prompt": "Reply ok.",
                "prompts": [{"name": "ask", "prompt": "Reply ok."}],
                "profiles": ["ask"],
                "max_requests": 4,
            }
        )
    )
    output = tmp_path / "out"
    run = ["llm-preflight", str(config), "--output-dir", str(output)]
    if replay:
        monkeypatch.setattr(sys, "argv", run)
        with pytest.raises(SystemExit) as saving:
            cli.main()
        # A mock-only run is inconclusive; it still saves its result.
        assert saving.value.code == 3
        [saved] = output.glob("*.json")
        run = ["llm-preflight", "--replay", str(saved), "--output-dir", str(output)]
    return run, output


@pytest.mark.parametrize("value", ["", ",", " "])
@pytest.mark.parametrize("flags", [[], ["--dry-run"], ["--replay"], ["--doctor"]])
def test_empty_tests_value_is_refused_before_any_request(
    tmp_path, monkeypatch, capsys, flags, value
):
    replay = flags == ["--replay"]
    run, output = _selection_run(monkeypatch, tmp_path, replay=replay)
    if replay:
        flags = []
    before = sorted(output.glob("*"))
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", [*run, *flags, "--tests", value])

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 2
    captured = capsys.readouterr()
    assert "--tests needs at least one test name" in captured.err
    assert captured.out == ""
    assert sorted(output.glob("*")) == before


_EMPTY_NAME_REFUSALS = [
    ("--prompt", "--prompt needs a prompt name"),
    ("--env", "--env needs an environment name"),
]


@pytest.mark.parametrize(("flag", "message"), _EMPTY_NAME_REFUSALS)
@pytest.mark.parametrize(
    "flags",
    [
        [],
        ["--dry-run"],
        ["--replay"],
        ["--replay", "--dry-run"],
        ["--doctor"],
        ["--pricing-check"],
        ["--catalog"],
        ["--contract-check"],
        ["--audit-source", "."],
        ["--diff", "a.json", "b.json"],
        ["--change-plan"],
        ["--quick", "Reply ok."],
    ],
    ids=lambda flags: "".join(flags[:2]) or "run",
)
def test_empty_prompt_or_env_value_is_refused_before_any_request(
    tmp_path, monkeypatch, capsys, flags, flag, message
):
    replay = flags[:1] == ["--replay"]
    run, output = _selection_run(monkeypatch, tmp_path, replay=replay)
    if replay:
        flags = flags[1:]
    before = sorted(output.glob("*"))
    capsys.readouterr()

    monkeypatch.setattr(sys, "argv", [*run, *flags, flag, ""])
    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 2
    captured = capsys.readouterr()
    assert message in captured.err
    assert captured.out == ""
    assert sorted(output.glob("*")) == before


@pytest.mark.parametrize(("flag", "message"), _EMPTY_NAME_REFUSALS)
def test_empty_prompt_or_env_value_is_refused_before_the_config_is_read(
    tmp_path, monkeypatch, capsys, flag, message
):
    missing = str(tmp_path / "missing.json")

    code, captured = _run_main(monkeypatch, capsys, missing, flag, "")

    assert code == 2
    assert message in captured.err


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--prompt", "", "--tests", "ask"], "--prompt needs a prompt name"),
        (["--prompt", "", "--migration-check"], "--prompt needs a prompt name"),
    ],
    ids=["tests", "migration-check"],
)
def test_an_empty_name_is_named_before_a_conflict(monkeypatch, capsys, flags, message):
    code, captured = _run_main(monkeypatch, capsys, *flags)

    assert code == 2
    assert message in captured.err


@pytest.mark.parametrize(
    "settings,flags,setting",
    [
        ({"repetitions": 0, "warmups": 1}, [], "repetitions"),
        ({"repetitions": 0, "warmups": 0}, [], "repetitions"),
        (
            {"repetitions": 0, "prompts": [{"name": "one", "prompt": "hi"}]},
            ["--prompt", "one"],
            "repetitions",
        ),
        (
            {"suite_repetitions": 0},
            ["--tests", "quick-migration-check"],
            "suite_repetitions",
        ),
        (
            {"suite_repetitions": 0},
            ["--tests", "quick-migration-check,load"],
            "suite_repetitions",
        ),
    ],
)
def test_dry_run_refuses_a_config_with_no_measured_request(
    monkeypatch, tmp_path, capsys, settings, flags, setting
):
    config = _write_mock_config(tmp_path, **settings)

    code, captured = _run_main(
        monkeypatch, capsys, str(config), *flags, "--dry-run", "--json"
    )

    assert code == 2
    assert f"'{setting}' is 0" in captured.err
    assert "would get no measured request" in captured.err
    assert captured.out == ""


def test_dry_run_with_no_measured_request_writes_no_receipt(
    monkeypatch, tmp_path, capsys
):
    config = _write_mock_config(tmp_path, repetitions=0)
    receipt = tmp_path / "receipt.json"

    code, captured = _run_main(
        monkeypatch,
        capsys,
        str(config),
        "--dry-run",
        "--approval-receipt",
        str(receipt),
        "--approval-note",
        "reviewed",
        "--approval-expires",
        "2099-01-01T00:00:00Z",
    )

    assert code == 2
    assert "'repetitions' is 0" in captured.err
    assert not receipt.exists()


def test_dry_run_refuses_zero_measured_requests_before_discovery(
    monkeypatch, tmp_path, capsys
):
    config = _write_mock_config(tmp_path, repetitions=0)
    discovered = []
    monkeypatch.setattr(
        "llm_preflight.catalog.resolve_models",
        lambda *a, **k: discovered.append(1) or [],
    )

    code, _ = _run_main(monkeypatch, capsys, str(config), "--dry-run")

    assert code == 2
    assert discovered == []


@pytest.mark.parametrize(
    "settings,flags,requests",
    [
        ({"suite_repetitions": 0}, ["--tests", "load"], 17),
        ({"repetitions": 0}, ["--tests", "load"], 17),
        ({"suite_repetitions": 0}, [], 6),
        ({"repetitions": 0}, ["--smoke"], 1),
    ],
)
def test_dry_run_plans_a_zero_count_no_selected_test_uses(
    monkeypatch, tmp_path, capsys, settings, flags, requests
):
    config = _write_mock_config(tmp_path, **settings)

    output = _run_cli(monkeypatch, capsys, str(config), *flags, "--dry-run", "--json")

    assert json.loads(output)["requests"] == requests
