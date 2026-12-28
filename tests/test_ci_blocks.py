"""`--ci` cannot be turned green by a data file in the repository or by old data."""

import json
import sys
from datetime import date, datetime, timedelta

import pytest

from llm_preflight import cli, clock, retirements

TODAY = date(2026, 12, 26)
URL = "https://example.com/models"
DEFAULT = ".llm-preflight/models.json"
RETIRED, RETIRING = "gpt-5", "claude-opus-4-5-20251101"
CASES = [("openai", RETIRED, "retired", 1), ("anthropic", RETIRING, "retiring", 3)]
COMMANDS = ["audit", "doctor", "dry-run", "migrate"]


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(TODAY.year, TODAY.month, TODAY.day, tzinfo=tz)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(clock, "today_utc", lambda: TODAY)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: TODAY)
    monkeypatch.setattr(clock, "datetime", Clock)
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    return tmp_path


def _overlay(root, provider, model, path=DEFAULT, **row):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    row = {"status": "active", "as_of": TODAY.isoformat(), "source_url": URL} | row
    document = {"schema_version": 1, "retirements": {provider: {model: row}}}
    target.write_text(json.dumps(document), encoding="utf-8")


def _run(monkeypatch, capsys, command, provider, model, *flags):
    config = {"prompt": "Reply ok.", "models": [{"provider": provider, "model": model}]}
    with open("benchmark.json", "w", encoding="utf-8") as handle:
        json.dump(config, handle)
    with open("app.py", "w", encoding="utf-8") as handle:
        handle.write(f'MODEL = "{model}"\n')
    arguments = {
        "audit": ["--audit-source", "app.py"],
        "doctor": ["benchmark.json", "--doctor"],
        "dry-run": ["benchmark.json", "--dry-run"],
        "migrate": ["migrate", "benchmark.json"],
    }[command]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *arguments, *flags])
    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _exit_lines(text):
    return [line for line in text.splitlines() if line.startswith("Exit ")]


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("provider,model,status,expected", CASES)
def test_default_overlay_cannot_clear_a_retired_model_under_ci(
    project, monkeypatch, capsys, command, provider, model, status, expected
):
    _overlay(project, provider, model)

    for flags in (["--ci"], ["--ci", "--json"]):
        code, out, err = _run(monkeypatch, capsys, command, provider, model, *flags)

        assert code == expected, out + err
        line = next(x for x in _exit_lines(out + err) if "--models-data" in x)
        assert f"{provider}:{model} is {status}" in line
        assert line.startswith(f"Exit {expected} (--ci)")
        assert "stale" not in err


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("provider,model,status,expected", CASES)
@pytest.mark.parametrize("path", ["mine.json", DEFAULT])
def test_explicit_models_data_still_decides(
    project, monkeypatch, capsys, command, provider, model, status, expected, path
):
    _overlay(project, provider, model, path)

    code, out, err = _run(
        monkeypatch, capsys, command, provider, model, "--ci", "--models-data", path
    )

    assert code == 0, out + err


def test_without_ci_the_audit_says_what_ci_would_do(project, monkeypatch, capsys):
    _overlay(project, "openai", RETIRED)

    code, out, _ = _run(monkeypatch, capsys, "audit", "openai", RETIRED)

    assert code == 0
    assert out.startswith("Decision: pass")
    assert "add --ci to exit 1" in _exit_lines(out)[0]
    assert f"openai:{RETIRED} is retired" in _exit_lines(out)[0]


def test_the_reported_decision_does_not_change(project, monkeypatch, capsys):
    _overlay(project, "openai", RETIRED)

    _, out, _ = _run(monkeypatch, capsys, "audit", "openai", RETIRED, "--ci", "--json")

    assert json.loads(out)["decision"] == "pass"


def test_a_named_default_path_stays_in_printed_commands(project, monkeypatch, capsys):
    _overlay(project, "openai", "my-model")

    _, out, _ = _run(
        monkeypatch,
        capsys,
        "dry-run",
        "openai",
        "gpt-4.1",
        "--models-data",
        DEFAULT,
    )

    assert f"--models-data {DEFAULT}" in out


def _aged(monkeypatch, age):
    row = {
        "status": "active",
        "as_of": (TODAY - timedelta(days=age)).isoformat(),
        "source_url": URL,
    }
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", {("openai", "gpt-old"): row})


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("age,expected", [(30, 0), (31, 0), (90, 0), (91, 3)])
def test_old_row_blocks_ci_after_the_grace(monkeypatch, capsys, command, age, expected):
    _aged(monkeypatch, age)

    code, out, err = _run(monkeypatch, capsys, command, "openai", "gpt-old", "--ci")

    assert code == expected, out + err


@pytest.mark.parametrize("command", COMMANDS)
def test_first_line_gives_the_data_age(monkeypatch, capsys, command):
    _aged(monkeypatch, 91)

    _, out, _ = _run(monkeypatch, capsys, command, "openai", "gpt-old")

    reviewed = (TODAY - timedelta(days=91)).isoformat()
    first = out.splitlines()[0]
    assert first.endswith(f"Oldest bundled row reviewed {reviewed}, 91 days ago.")


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("age,expected", [(90, 0), (91, 3)])
def test_default_overlay_cannot_refresh_an_old_row_under_ci(
    project, monkeypatch, capsys, command, age, expected
):
    _aged(monkeypatch, age)
    _overlay(project, "openai", "gpt-old")

    for flags in (["--ci"], ["--ci", "--json"]):
        code, out, err = _run(monkeypatch, capsys, command, "openai", "gpt-old", *flags)

        assert code == expected, out + err
        lines = [x for x in _exit_lines(out + err) if "--models-data" in x]
        assert bool(lines) == bool(expected)
        for line in lines:
            assert "openai:gpt-old is more than 90 days old" in line


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("path", ["mine.json", DEFAULT])
def test_named_file_refreshes_an_old_row(project, monkeypatch, capsys, command, path):
    _aged(monkeypatch, 91)
    _overlay(project, "openai", "gpt-old", path)
    flags = ["--ci", "--models-data", path]

    code, out, err = _run(monkeypatch, capsys, command, "openai", "gpt-old", *flags)

    assert code == 0, out + err


@pytest.mark.parametrize("command", COMMANDS)
def test_model_only_the_default_file_holds_follows_it(
    project, monkeypatch, capsys, command
):
    _aged(monkeypatch, 91)
    _overlay(project, "openai", "gpt-mine")

    code, out, err = _run(monkeypatch, capsys, command, "openai", "gpt-mine", "--ci")

    assert code == 0, out + err


@pytest.mark.parametrize("row", [None, {}, {"as_of": "2026-01-01"}])
def test_default_overlay_leaves_a_vertex_dated_id_at_exit_3(
    project, monkeypatch, capsys, row
):
    model = "claude-opus-4@20250514"
    if row is not None:
        _overlay(project, "anthropic", "claude-opus-4", **row)

    code, out, err = _run(monkeypatch, capsys, "audit", "anthropic", model, "--ci")

    assert code == 3, out + err
    assert "is retired in the bundled snapshot" not in _exit_lines(out)[0]


def _rows(root, path=DEFAULT, **providers):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    row = {"status": "active", "as_of": TODAY.isoformat(), "source_url": URL}
    document = {
        "schema_version": 1,
        "retirements": {
            provider: {model: row | {"as_of": as_of}}
            for provider, (model, as_of) in providers.items()
        },
    }
    target.write_text(json.dumps(document), encoding="utf-8")


FRESH = TODAY.isoformat()
STALE = (TODAY - timedelta(days=45)).isoformat()


@pytest.mark.parametrize("command", COMMANDS)
def test_second_provider_rows_cannot_clear_a_retired_alias(
    project, monkeypatch, capsys, command
):
    model = "claude-opus-4-1"
    _rows(project, anthropic=(model, FRESH), openai=(model, STALE))

    code, out, err = _run(monkeypatch, capsys, command, "anthropic", model, "--ci")

    assert code == 1, out + err
    line = next(x for x in _exit_lines(out + err) if "--models-data" in x)
    assert f"anthropic:{model} is retired" in line


@pytest.mark.parametrize("command", COMMANDS)
def test_an_added_snapshot_cannot_unmap_a_retired_alias(
    project, monkeypatch, capsys, command
):
    model = "claude-sonnet-4-5"
    _rows(project, anthropic=(f"{model}-20261201", FRESH))

    code, out, err = _run(monkeypatch, capsys, command, "anthropic", model, "--ci")
    bare = _run(
        monkeypatch,
        capsys,
        command,
        "anthropic",
        model,
        "--ci",
        "--models-data",
        DEFAULT,
    )

    assert code == 1, out + err
    line = next(x for x in _exit_lines(out + err) if "--models-data" in x)
    assert f"anthropic:{model} is retired" in line
    assert bare[0] == 3, bare[1] + bare[2]


def test_named_file_still_picks_the_provider_of_an_alias(project, monkeypatch, capsys):
    model = "claude-opus-4-1"
    _rows(project, "mine.json", anthropic=(model, FRESH), openai=(model, STALE))

    code, out, _ = _run(
        monkeypatch,
        capsys,
        "audit",
        "anthropic",
        model,
        "--ci",
        "--json",
        "--models-data",
        "mine.json",
    )

    assert code == 0
    assert json.loads(out)["references"][0]["provider"] == "openai"


@pytest.mark.parametrize("path", ["mine.json", DEFAULT])
@pytest.mark.parametrize("status_as_of", [FRESH, STALE])
def test_vertex_dated_id_names_the_bundled_row(
    project, monkeypatch, capsys, path, status_as_of
):
    _rows(project, path, anthropic=("claude-opus-4", status_as_of))
    flags = ["--json"] if path == DEFAULT else ["--json", "--models-data", path]
    model = "claude-opus-4@20250514"

    _, out, _ = _run(monkeypatch, capsys, "audit", "anthropic", model, *flags)

    verdict = json.loads(out)["references"][0]["retirement"]
    assert verdict["alias_candidates"] == ["claude-opus-4-20250514"]


@pytest.mark.parametrize("provider,model,status,expected", [CASES[0], CASES[1]])
def test_an_oversized_file_keeps_a_held_retirement(
    project, monkeypatch, capsys, provider, model, status, expected
):
    _overlay(project, provider, model)
    (project / "src").mkdir()
    (project / "src" / "app.py").write_text(f'MODEL = "{model}"\n', encoding="utf-8")
    (project / "src" / "big.py").write_text(
        " " * (2 * 1024 * 1024 + 1), encoding="utf-8"
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--audit-source", "src", "--ci"])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    out = capsys.readouterr().out
    assert exit_info.value.code == expected, out
    assert f"{provider}:{model} is {status}" in _exit_lines(out)[0]
    assert "over the size limit" in out


@pytest.mark.parametrize("age", [31, 91])
def test_an_oversized_file_blocks_whatever_the_data_age(
    project, monkeypatch, capsys, age
):
    _aged(monkeypatch, age)
    (project / "src").mkdir()
    (project / "src" / "app.py").write_text('MODEL = "gpt-old"\n', encoding="utf-8")
    (project / "src" / "big.py").write_text(
        " " * (2 * 1024 * 1024 + 1), encoding="utf-8"
    )
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--audit-source", "src", "--ci"])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    out = capsys.readouterr().out
    assert exit_info.value.code == 3, out
    assert out.splitlines()[0].endswith(f"{age} days ago.")


UNMAPPED = ["gpt-4o-search-preview", "gpt-4o-mini-search-preview"]


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("age", [0, 45])
@pytest.mark.parametrize("model", UNMAPPED)
def test_default_overlay_cannot_clear_an_unmapped_alias_under_ci(
    project, monkeypatch, capsys, command, age, model
):
    as_of = (TODAY - timedelta(days=age)).isoformat()
    _overlay(project, "openai", model, as_of=as_of)

    for flags in (["--ci"], ["--ci", "--json"]):
        code, out, err = _run(monkeypatch, capsys, command, "openai", model, *flags)

        assert code == 3, out + err
        line = next(x for x in _exit_lines(out + err) if "--models-data" in x)
        assert f"openai:{model} is alias_unmapped" in line


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("status,expected", [("deprecated", 3), ("retired", 1)])
def test_a_stricter_row_for_an_unmapped_alias_still_decides(
    project, monkeypatch, capsys, command, status, expected
):
    model = UNMAPPED[0]
    shutdown = "2027-06-01" if status == "deprecated" else "2026-06-01"
    _overlay(project, "openai", model, status=status, retirement_date=shutdown)

    code, out, err = _run(monkeypatch, capsys, command, "openai", model, "--ci")

    assert code == expected, out + err
    assert "is alias_unmapped in the bundled snapshot" not in out + err


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("age,expected", [(0, 0), (45, 3)])
def test_named_file_still_decides_an_unmapped_alias(
    project, monkeypatch, capsys, command, age, expected
):
    model = UNMAPPED[0]
    as_of = (TODAY - timedelta(days=age)).isoformat()
    _overlay(project, "openai", model, as_of=as_of)
    flags = ["--ci", "--models-data", DEFAULT]

    code, out, err = _run(monkeypatch, capsys, command, "openai", model, *flags)

    assert code == expected, out + err


def test_without_ci_an_unmapped_alias_row_changes_nothing(project, monkeypatch, capsys):
    _overlay(project, "openai", UNMAPPED[0])

    code, out, _ = _run(monkeypatch, capsys, "audit", "openai", UNMAPPED[0], "--json")

    assert code == 0
    assert json.loads(out)["decision"] == "pass"


def test_the_audit_line_counts_a_held_alias_as_unmapped(project, monkeypatch, capsys):
    _overlay(project, "openai", UNMAPPED[0])

    _, out, _ = _run(monkeypatch, capsys, "audit", "openai", UNMAPPED[0], "--ci")

    line = _exit_lines(out)[0]
    assert "1 alias could not be mapped" in line
    assert "is retiring or its snapshot row is stale" not in line


def test_an_unknown_route_to_an_unmapped_alias_does_not_block(
    project, monkeypatch, capsys
):
    _overlay(project, "openai", UNMAPPED[0])
    model = f"foo/{UNMAPPED[0]}"

    code, out, err = _run(monkeypatch, capsys, "audit", "openai", model, "--ci")

    assert code == 0, out + err


def test_a_default_overlay_that_retires_an_old_active_row_holds_nothing(
    project, monkeypatch, capsys
):
    provider, model = "anthropic", "claude-fable-5-2"
    bundled = retirements.PUBLIC_RETIREMENTS[(provider, model)]
    assert bundled["status"] == "active"
    today = date.fromisoformat(bundled["as_of"]) + timedelta(days=91)
    _overlay(project, provider, model, status="retired", as_of=today.isoformat())
    monkeypatch.setattr(clock, "today_utc", lambda: today)

    _, out, err = _run(monkeypatch, capsys, "dry-run", provider, model, "--ci")

    assert f"{provider}/{model}: retired" in out
    assert "more than 90 days old" not in out + err
