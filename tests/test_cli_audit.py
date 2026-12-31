import json
import os
import shutil
import subprocess
import sys
from datetime import date as _date

import pytest
from cli_helpers import _cap_cli, _capped_config, _run_cli

from llm_preflight import cli, reporting
from llm_preflight import plan as planning
from llm_preflight import retirements as _retirements

_RETIREMENT_URL = "https://example.test/deprecations"
_RETIREMENT_TABLE = {
    ("openai", "gpt-gone"): {
        "status": "deprecated",
        "retirement_date": "2026-10-01",
        "replacement": "gpt-new",
        "as_of": "2026-10-01",
        "source_url": _RETIREMENT_URL,
    },
    ("openai", "gpt-going"): {
        "status": "deprecated",
        "retirement_date": "2027-04-01",
        "as_of": "2026-10-01",
        "source_url": _RETIREMENT_URL,
    },
    ("openai", "gpt-new"): {
        "status": "active",
        "as_of": "2026-10-01",
        "source_url": _RETIREMENT_URL,
    },
    ("openai", "gpt-old-row"): {
        "status": "deprecated",
        "retirement_date": "2027-01-01",
        "replacement": "gpt-new",
        "as_of": "2026-01-01",
        "source_url": _RETIREMENT_URL,
    },
}


@pytest.fixture
def retirement_table(monkeypatch):
    monkeypatch.setattr(_retirements, "PUBLIC_RETIREMENTS", _RETIREMENT_TABLE)

    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 9))


def _audit_text(monkeypatch, capsys, tmp_path, *flags):
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), *flags]
    )
    cli.main()
    return _without_data_age(capsys.readouterr().out.splitlines())


def _without_data_age(lines):
    """The data age ends the first line; `test_ci_blocks` checks it."""
    return [lines[0].split(" Oldest bundled row ")[0], *lines[1:]]


def test_scan_text_shows_the_expiry_notice_without_changing_the_exit(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 25))
    (tmp_path / "app.py").write_text('a = "gpt-new"\n')
    lines = _audit_text(monkeypatch, capsys, tmp_path)
    assert any("valid until 2026-10-31" in line for line in lines)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 20))
    lines = _audit_text(monkeypatch, capsys, tmp_path)
    assert not any("valid until" in line for line in lines)


def test_audit_source_leads_with_the_verdict_and_groups_findings_by_model(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / "app.py").write_text('a = "gpt-going"\nb = "gpt-gone"\n')
    (tmp_path / "other.py").write_text('c = "gpt-gone"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines == [
        (
            "Decision: fail — 2 files audited; 3 model references: 2 retired, "
            "1 retiring or stale, 0 unknown."
        ),
        "Exit 0 — add --ci to exit 1 on this decision.",
        (
            "Files: every file under the path; .gitignore is not applied because "
            "git is not installed."
        ),
        "Coverage: 3 model references found, 0 unknown, 0 runtime-built, 0 skipped.",
        "Retired:",
        "  gpt-gone (2 references) — retired 2026-10-01, replacement gpt-new",
        "    app.py:2",
        "    other.py:1",
        (
            '    Next: llm-preflight --quick "<your prompt>" '
            "--models openai:gpt-gone,openai:gpt-new --dry-run"
        ),
        "Retiring or stale:",
        (
            "  gpt-going (1 reference) — retiring 2027-04-01, no single replacement "
            "recorded"
        ),
        "    app.py:1",
        (
            "    Next: no single replacement recorded; read the page, choose one and "
            f"preflight it ({_RETIREMENT_URL})"
        ),
    ]


def test_audit_source_exit_is_zero_without_ci(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "app.py").write_text('a = "gpt-gone"\n')
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path)])
    cli.main()  # no SystemExit


@pytest.mark.parametrize(
    ("source", "without_ci", "code", "with_ci"),
    [
        (
            'a = "gpt-gone"\n',
            "Exit 0 — add --ci to exit 1 on this decision.",
            1,
            "Exit 1 (--ci): a referenced model is retired.",
        ),
        (
            'a = "gpt-going"\n',
            "Exit 0 — add --ci to exit 3 on this decision.",
            3,
            (
                "Exit 3 (--ci): a referenced model is retiring or its snapshot row "
                "is stale."
            ),
        ),
        (
            'a = "gpt-new"\n',
            "Exit 0 — --ci also exits 0 on this decision.",
            0,
            "Exit 0 (--ci): no referenced model has a retirement finding in the snapshot.",
        ),
    ],
)
def test_audit_source_second_line_states_the_exit_semantics(
    monkeypatch, tmp_path, capsys, retirement_table, source, without_ci, code, with_ci
):
    (tmp_path / "app.py").write_text(source)

    assert _audit_text(monkeypatch, capsys, tmp_path)[1] == without_ci

    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )
    if code:
        with pytest.raises(SystemExit) as exc_info:
            cli.main()
        assert exc_info.value.code == code
    else:
        cli.main()
    assert capsys.readouterr().out.splitlines()[1] == with_ci


def _many_retired_models(monkeypatch, tmp_path, count, locations):
    table = {
        ("openai", f"gpt-r{index:02d}"): {
            "status": "deprecated",
            "retirement_date": "2026-10-01",
            "as_of": "2026-10-01",
            "source_url": _RETIREMENT_URL,
        }
        for index in range(count)
    }
    table[("openai", "gpt-going")] = _RETIREMENT_TABLE[("openai", "gpt-going")]
    monkeypatch.setattr(_retirements, "PUBLIC_RETIREMENTS", table)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 9))
    source = [f'a = "gpt-r{index:02d}"' for index in range(count)]
    source += ['b = "gpt-r00"'] * (locations - 1)
    source.append('c = "gpt-going"')
    (tmp_path / "app.py").write_text("\n".join(source) + "\n")


def test_audit_source_caps_model_groups_and_locations_by_default(
    monkeypatch, tmp_path, capsys
):
    models = reporting._AUDIT_MODEL_LIMIT + 2
    locations = reporting._AUDIT_LOCATION_LIMIT + 4
    _many_retired_models(monkeypatch, tmp_path, models, locations)

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    groups = [line for line in lines if line.startswith("  gpt-")]
    assert len(groups) == reporting._AUDIT_MODEL_LIMIT
    assert groups[0] == (
        f"  gpt-r00 ({locations} references) — retired 2026-10-01, no single "
        "replacement recorded"
    )
    assert "Retiring or stale:" not in lines
    assert "    4 more locations — use --all" in lines
    assert lines[-1] == "3 more models (2 retired, 1 retiring or stale) — use --all"
    first_group = lines[lines.index(groups[0]) + 1 :]
    assert first_group[: reporting._AUDIT_LOCATION_LIMIT + 1] == [
        *(f"    app.py:{line}" for line in (1, models + 1, models + 2)),
        "    4 more locations — use --all",
    ]


def test_audit_source_all_prints_every_group_and_location(
    monkeypatch, tmp_path, capsys
):
    models = reporting._AUDIT_MODEL_LIMIT + 2
    locations = reporting._AUDIT_LOCATION_LIMIT + 4
    _many_retired_models(monkeypatch, tmp_path, models, locations)

    lines = _audit_text(monkeypatch, capsys, tmp_path, "--all")

    assert len([line for line in lines if line.startswith("  gpt-")]) == models + 1
    assert len([line for line in lines if line.startswith("    app.py:")]) == (
        models + locations
    )
    assert not [line for line in lines if "use --all" in line]
    assert lines.index("Retired:") < lines.index("Retiring or stale:")


def test_audit_source_collapses_references_without_a_retirement_finding(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "app.py").write_text(
        'a = "gpt-mystery"\nb = "gpt-mystery"\nc = "gpt-other"\nd = "gpt-gone"\n'
    )

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[-1] == (
        "Unknown (no data): 3 references, 3 also without a bundled price "
        "— use --all to list them."
    )
    assert not [line for line in lines if "gpt-mystery" in line]

    lines = _audit_text(monkeypatch, capsys, tmp_path, "--all")

    head = "Unknown (no data): 3 references, 3 also without a bundled price:"
    unknown = lines[lines.index(head) :]
    assert unknown == [
        head,
        "  name not shown (3 references)",
        "    app.py:1",
        "    app.py:2",
        "    app.py:3",
    ]


def test_audit_source_all_requires_audit_source(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--all"])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 2
    assert "--all requires --audit-source" in capsys.readouterr().err


def test_audit_source_json_keeps_its_contract_and_is_never_capped(
    monkeypatch, tmp_path, capsys
):
    models = reporting._AUDIT_MODEL_LIMIT + 2
    _many_retired_models(
        monkeypatch, tmp_path, models, reporting._AUDIT_LOCATION_LIMIT + 4
    )
    monkeypatch.setattr(shutil, "which", lambda name: None)

    payloads = []
    for flags in ([], ["--all"]):
        monkeypatch.setattr(
            sys,
            "argv",
            ["llm-preflight", "--audit-source", str(tmp_path), "--json", *flags],
        )
        cli.main()
        payloads.append(json.loads(capsys.readouterr().out))

    assert payloads[0] == payloads[1]
    report = payloads[0]
    assert set(report) == {
        "root",
        "network_accessed",
        "files_scanned",
        "file_selection",
        "file_selection_reason",
        "files_unreadable",
        "references",
        "coverage",
        "unresolved",
        "findings",
        "ok",
        "decision",
        "next_commands",
        "retirement_snapshot",
        "confidence",
        "notes",
        "models_data",
        "call_sites",
        "call_summary",
    }
    assert report["file_selection"] == "filesystem"
    assert len(report["references"]) == models + reporting._AUDIT_LOCATION_LIMIT + 4
    assert report["findings"] == report["references"]
    assert report["decision"] == "fail"


@pytest.mark.parametrize(
    ("source", "code"),
    [('a = "gpt-gone"\n', 1), ('a = "gpt-going"\n', 3)],
)
def test_audit_source_ci_exits_on_the_verdict(
    monkeypatch, tmp_path, capsys, retirement_table, source, code
):
    (tmp_path / "app.py").write_text(source)
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "--audit-source", str(tmp_path), "--ci", "--json"],
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == code
    assert json.loads(capsys.readouterr().out)["decision"] in {"fail", "inconclusive"}


@pytest.mark.parametrize(
    "reference",
    [
        "gpt-daybreak-blue-latest",
        "gpt-daybreak-red-latest",
        "openai/gpt-daybreak-red-latest",
    ],
)
def test_audit_source_ci_reports_the_daybreak_latest_aliases(
    monkeypatch, tmp_path, capsys, reference
):
    (tmp_path / "app.py").write_text(f'model = "{reference}"\n')
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "--audit-source", str(tmp_path), "--ci", "--json"],
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 3
    report = json.loads(capsys.readouterr().out)
    assert report["decision"] == "inconclusive"
    assert reference.removeprefix("openai/") in json.dumps(report)


def test_audit_source_ci_passes_on_unknown_ids(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "app.py").write_text('a = "gpt-5.4-mini"\n')
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )
    cli.main()
    assert "Decision: none" in capsys.readouterr().out


def test_audit_source_reports_none_when_no_reference_is_in_the_snapshot(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "app.py").write_text('a = "gpt-5.4-mini"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[0] == (
        "Decision: none (1 of 1 model reference has no snapshot row) — "
        "1 file audited; 1 model reference: 0 retired, 0 retiring or stale, "
        "1 unknown."
    )
    assert lines[1] == "Exit 0 — --ci also exits 0 on this decision."
    assert len(lines) == 5


def _doctor_config(tmp_path, model):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps({"prompt": "hi", "models": [{"provider": "openai", "model": model}]})
    )
    return config


def test_doctor_prints_a_retirement_warning_and_exits_zero(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = _doctor_config(tmp_path, "gpt-going")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--doctor", "--no-env-file"]
    )
    cli.main()
    out = capsys.readouterr().out
    assert "Doctor: ok" in out
    assert "- warning: gpt-going: retirement announced for 2027-04-01" in out
    assert "Next:" in out
    assert f"  gpt-going: no single replacement recorded; see {_RETIREMENT_URL}" in out


def test_doctor_ci_exits_three_on_a_retiring_model(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = _doctor_config(tmp_path, "gpt-going")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--doctor", "--ci", "--no-env-file"]
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 3


def test_doctor_prints_a_stale_row_warning_and_ci_exits_three(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = _doctor_config(tmp_path, "gpt-old-row")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--doctor", "--no-env-file"]
    )
    cli.main()
    out = capsys.readouterr().out
    assert "Doctor: ok" in out
    assert (
        "- warning: gpt-old-row: retirement announced for 2027-01-01; snapshot row "
        "reviewed 2026-01-01 is older than 30 days" in out
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--doctor", "--ci", "--no-env-file"]
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 3


def test_audit_source_that_reads_no_file_says_so_and_ci_is_inconclusive(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / "README.md").write_text('model = "gpt-gone"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines == [
        (
            "Decision: inconclusive — nothing was audited: the path holds no "
            "source file outside skipped directories."
        ),
        "Exit 0 — add --ci to exit 3 on this decision.",
        (
            "Files: every file under the path; .gitignore is not applied because "
            "git is not installed."
        ),
    ]
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 3
    assert capsys.readouterr().out.splitlines()[1] == (
        "Exit 3 (--ci): no file was audited, so nothing is verified."
    )


def test_audit_source_that_could_read_no_file_says_so_and_ci_is_inconclusive(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / "models.json").write_text('{"model": "gpt-gone"}\n', encoding="utf-16")

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[0] == (
        "Decision: inconclusive — nothing was audited: no selected file "
        "is readable UTF-8 text within the size limit."
    )
    assert (
        lines[-1]
        == "Not audited: 1 file or folder that could not be opened or read as UTF-8 text, or over the size limit."
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 3


def test_audit_source_mentions_unreadable_files_after_the_file_selection(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / "app.py").write_text('a = "gpt-new"\n')
    (tmp_path / "a.json").write_text("{}", encoding="utf-16")
    (tmp_path / "b.json").write_text("{}", encoding="utf-16")

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[0].startswith("Decision: inconclusive — 1 file audited; ")
    assert (
        lines[3]
        == "Not audited: 2 files or folders that could not be opened or read as UTF-8 text, or over the size limit."
    )


def test_audit_source_prints_a_name_that_is_not_utf8_as_utf8_text(
    monkeypatch, tmp_path, capsys, retirement_table, non_utf8_file_names
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / os.fsdecode(b"bad\xff.py")).write_text('a = "gpt-gone"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)
    report = json.loads("\n".join(_audit_text(monkeypatch, capsys, tmp_path, "--json")))

    assert "    bad\\xff.py:1" in lines
    assert report["references"][0]["path"] == "bad\\xff.py"
    # A lone surrogate cannot be encoded, so these fail on any escaped byte.
    "\n".join(lines).encode("utf-8")
    json.dumps(report, ensure_ascii=False).encode("utf-8")


def test_audit_source_names_the_unlisted_files_when_git_lists_none(
    monkeypatch, tmp_path, capsys
):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "README.md").write_text("notes\n")

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[0] == (
        "Decision: inconclusive — nothing was audited: git lists no tracked or "
        "unignored source file under the path."
    )


def test_audit_source_prints_a_retired_model_without_a_recorded_date(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(
        _retirements,
        "PUBLIC_RETIREMENTS",
        {
            ("openai", "gpt-undated"): {
                "status": "retired",
                "as_of": "2026-10-01",
                "source_url": _RETIREMENT_URL,
            }
        },
    )
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 9))
    (tmp_path / "app.py").write_text('a = "gpt-undated"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[lines.index("Retired:") + 1] == (
        "  gpt-undated (1 reference) — retired (date not recorded), no single "
        "replacement recorded"
    )


def test_audit_source_prints_a_retiring_model_without_a_recorded_date(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(
        _retirements,
        "PUBLIC_RETIREMENTS",
        {
            ("openai", "gpt-undated"): {
                "status": "deprecated",
                "as_of": "2026-10-01",
                "source_url": _RETIREMENT_URL,
            }
        },
    )
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 9))
    (tmp_path / "app.py").write_text('a = "gpt-undated"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert any(
        "retiring (date not recorded)" in line and "to be announced" not in line
        for line in lines
    )


def test_audit_source_terminal_output_shows_a_stale_reference(
    monkeypatch, tmp_path, capsys, retirement_table
):
    row = _RETIREMENT_TABLE[("openai", "gpt-old-row")]
    monkeypatch.setitem(
        _RETIREMENT_TABLE,
        ("openai", "gpt-old-row"),
        {**row, "status": "active", "retirement_date": None},
    )
    (tmp_path / "app.py").write_text('a = "gpt-old-row"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[0].startswith("Decision: inconclusive — ")
    assert lines[0].endswith(": 0 retired, 1 retiring or stale, 0 unknown.")
    assert lines[4:] == [
        "Retiring or stale:",
        (
            "  gpt-old-row (1 reference) — snapshot stale (snapshot row reviewed "
            "2026-01-01 is older than 30 days)"
        ),
        "    app.py:1",
        (
            '    Next: llm-preflight --quick "<your prompt>" '
            "--models openai:gpt-old-row,openai:gpt-new --dry-run"
        ),
    ]


def test_doctor_exits_one_on_a_retired_model_with_or_without_ci(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = _doctor_config(tmp_path, "gpt-gone")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--doctor", "--no-env-file"]
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "- fail: gpt-gone: retired on 2026-10-01" in out
    assert "Next:" in out
    assert (
        '  llm-preflight --quick "<your prompt>" '
        "--models openai:gpt-gone,openai:gpt-new --dry-run" in out
    )


def _dry_run_config(tmp_path, *models):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "repetitions": 1,
                "warmups": 0,
                "models": [{"provider": "openai", "model": m} for m in models],
            }
        )
    )
    return config


def test_dry_run_plan_breaks_down_the_profiles_the_config_selects():
    config = {
        "prompt": "hi",
        "models": [{"provider": "openai", "model": "gpt-5.4-mini"}],
        "profiles": "support-classification,strict-json-extraction",
    }
    selected = planning.dry_run_plan(
        {k: v for k, v in config.items() if k != "profiles"},
        "support-classification,strict-json-extraction",
    )

    plan = planning.dry_run_plan(config)

    assert (
        plan["tests"]
        == selected["tests"]
        == ["strict-json-extraction", "support-classification"]
    )
    assert plan["test_breakdown"] == selected["test_breakdown"]
    assert plan["requests"] == selected["requests"]
    assert [item["name"] for item in plan["test_breakdown"]] == plan["tests"]


def test_dry_run_omits_a_next_command_whose_replacement_is_already_selected(
    monkeypatch, tmp_path, capsys, retirement_table
):
    config = _dry_run_config(tmp_path, "gpt-gone", "gpt-new")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--no-env-file"]
    )
    cli.main()
    out = capsys.readouterr().out
    assert (
        "- openai/gpt-gone: retired 2026-10-01 — provider names gpt-new as the "
        "replacement; it is already in this plan (" in out
    )
    assert "preview it with the next command" not in out
    assert "Next:" not in out


def test_dry_run_json_omits_a_next_command_whose_replacement_is_already_selected(
    monkeypatch, tmp_path, capsys, retirement_table
):
    config = _dry_run_config(tmp_path, "gpt-gone", "gpt-new", "gpt-old-row")
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--dry-run", "--json", "--no-env-file"],
    )
    cli.main()
    retirements = json.loads(capsys.readouterr().out)["retirements"]
    gone = retirements["models"][0]
    assert gone["model"] == "gpt-gone"
    assert gone["next_step"].startswith(
        "provider names gpt-new as the replacement; it is already in this plan ("
    )
    assert "next_command" not in gone
    assert retirements["next_commands"] == []


def test_dry_run_text_prints_the_next_commands_the_plan_carries():
    command = (
        'llm-preflight --quick "<your prompt>" --models openai:a,openai:b --dry-run'
    )
    entry = {
        "provider": "openai",
        "model": "a",
        "status": "retired",
        "retirement_date": "2026-10-01",
        "replacement": "b",
        "source_url": _RETIREMENT_URL,
        "next_step": "provider names b as the replacement",
        "next_command": command,
    }
    plan = {
        "benchmark": "plan",
        "models": [{"provider": "openai", "model": "a"}],
        "tests": ["config prompt"],
        "requests": 1,
        "possible_requests": 1,
        "retry_max_attempts": 1,
        "estimated_cost_usd": None,
        "maximum_estimated_cost_usd": None,
        "pricing_warnings": [],
        "configuration_warnings": [],
        "save_responses": False,
        "stop_on": "none",
        "retirements": {
            "summary": {"retired": 1},
            "models": [entry],
            "next_commands": [],
        },
    }

    assert "Next:" not in reporting.format_dry_run_plan(plan)
    plan["retirements"]["next_commands"] = [command]
    assert f"Next:\n  {command}" in reporting.format_dry_run_plan(plan)


def test_dry_run_json_carries_the_retirement_report(
    monkeypatch, tmp_path, capsys, retirement_table
):
    config = _dry_run_config(tmp_path, "gpt-going")
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--dry-run", "--json", "--no-env-file"],
    )
    cli.main()
    plan = json.loads(capsys.readouterr().out)
    assert plan["retirements"]["decision"] == "inconclusive"
    assert plan["retirements"]["models"][0]["status"] == "retiring"


@pytest.mark.parametrize(("model", "code"), [("gpt-gone", 1), ("gpt-going", 3)])
def test_dry_run_ci_exits_on_the_retirement_verdict(
    monkeypatch, tmp_path, capsys, retirement_table, model, code
):
    config = _dry_run_config(tmp_path, model)
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--dry-run", "--ci", "--no-env-file"],
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == code


def test_dry_run_without_ci_exits_zero_on_a_retired_model(
    monkeypatch, tmp_path, capsys, retirement_table
):
    config = _dry_run_config(tmp_path, "gpt-gone")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--no-env-file"]
    )
    cli.main()


def test_expiry_notice_does_not_change_decision_or_exit(
    monkeypatch, tmp_path, capsys, retirement_table
):
    # The selected row was reviewed 2026-10-01, so its window ends 2026-10-31.
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 25))
    config = _dry_run_config(tmp_path, "gpt-new")
    argv = ["llm-preflight", str(config), "--dry-run", "--no-env-file"]
    monkeypatch.setattr(sys, "argv", [*argv, "--ci"])
    cli.main()
    assert "valid until 2026-10-31" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", [*argv, "--json"])
    cli.main()
    plan = json.loads(capsys.readouterr().out)
    assert plan["retirements"]["snapshot"]["valid_until"] == "2026-10-31"
    assert plan["retirements"]["decision"] == "pass"
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 20))
    monkeypatch.setattr(sys, "argv", argv)
    cli.main()
    assert "valid until" not in capsys.readouterr().out


def test_expiry_notice_is_skipped_when_no_selected_model_has_a_row(
    monkeypatch, tmp_path, capsys, retirement_table
):
    # The table's oldest row ends 2026-01-31; that bundled-wide date must not show.
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 1, 25))
    (tmp_path / "app.py").write_text('a = "gpt-5.4-mini"\n')
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert not any(
        "valid until" in x for x in _audit_text(monkeypatch, capsys, tmp_path)
    )
    config = _dry_run_config(tmp_path, "gpt-5.4-mini")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--no-env-file"]
    )
    cli.main()
    assert "valid until" not in capsys.readouterr().out


def test_doctor_text_shows_the_expiry_notice(
    monkeypatch, tmp_path, capsys, retirement_table
):
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 25))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = _dry_run_config(tmp_path, "gpt-new")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--doctor", "--no-env-file"]
    )
    cli.main()
    assert "valid until 2026-10-31" in capsys.readouterr().out


def test_dry_run_prints_no_retirement_block_when_all_unknown(
    monkeypatch, tmp_path, capsys, retirement_table
):
    config = _dry_run_config(tmp_path, "gpt-5.4-mini")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--no-env-file"]
    )
    cli.main()
    assert "Retirements:" not in capsys.readouterr().out


def test_dry_run_keeps_direct_replacement_command_for_providerless_proxy(
    retirement_table,
):
    config = {
        "prompt": "hi",
        "repetitions": 1,
        "warmups": 0,
        "models": [
            {"provider": "openai", "model": "gpt-gone"},
            {"model": "gpt-new", "base_url": "https://proxy.example/v1"},
        ],
    }

    plan = planning.dry_run_plan(config, today=_date(2026, 10, 9))

    retired = plan["retirements"]["models"][0]
    command = (
        'llm-preflight --quick "<your prompt>" '
        "--models openai:gpt-gone,openai:gpt-new --dry-run"
    )
    assert retired["next_command"] == command
    assert plan["retirements"]["next_commands"] == [command]
    assert "already in this plan" not in retired["next_step"]
    assert command in reporting.format_dry_run_plan(plan)


def test_dry_run_plan_keys_unchanged():
    plan = planning.dry_run_plan(
        {"prompt": "hi", "models": [{"provider": "mock", "model": "local"}]}
    )
    assert set(plan) == {
        "benchmark", "models", "tests", "test_breakdown", "requests",
        "possible_requests", "retry_max_attempts", "estimated_cost_usd",
        "maximum_estimated_cost_usd", "budget_limits", "pricing_warnings",
        "pricing_coverage", "retirements", "configuration_warnings", "presets",
        "request", "save_responses", "stop_on",
    }  # fmt: skip


def _unreadable_change_plan_repository(tmp_path, name):
    def git(*args):
        subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, text=True, capture_output=True
        )

    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test User")
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"prompt":"Reply with ok","validation":{"exact":"ok"},'
        '"models":[{"provider":"mock","model":"local","response":"ok"}]}'
    )
    git("add", "benchmark.json")
    git("commit", "-m", "initial")
    (tmp_path / name).write_bytes(b"\xff\xfe\x00")
    return config


def test_change_plan_text_and_json_agree_on_an_unreadable_file(
    monkeypatch, tmp_path, capsys
):
    config = _unreadable_change_plan_repository(tmp_path, "blob.py")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--change-plan", "HEAD", "--json"]
    )
    cli.main()
    plan = json.loads(capsys.readouterr().out)["change_plan"]
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--change-plan", "HEAD"]
    )
    cli.main()
    text = capsys.readouterr().out

    assert plan["files_unreadable"] == 1
    assert plan["unreadable_files"] == ["blob.py"]
    assert plan["plan_incomplete"] is True
    assert plan["notes"][0] in text
    assert "    blob.py" in text.splitlines()


def test_change_plan_text_escapes_an_unreadable_name(monkeypatch, tmp_path, capsys):
    config = _unreadable_change_plan_repository(tmp_path, "bad\nname.py")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--change-plan", "HEAD"]
    )

    cli.main()

    lines = capsys.readouterr().out.splitlines()
    assert "    bad\\nname.py" in lines
    assert "name.bin" not in lines


_URL_PARTS = (
    "https://proxy.example:8443/SENTINELPATH/v1;SENTINELPARAM=1"
    "?key=SENTINELQUERY#SENTINELFRAG"
)
_SENTINELS = ("SENTINELPATH", "SENTINELPARAM", "SENTINELQUERY")
_MASKED_URL = "https://proxy.example:8443/[REDACTED]"


def _token_url_config(tmp_path):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "ok",
                "models": [
                    {
                        "provider": "openai_compatible",
                        "model": "router",
                        "base_url": _URL_PARTS,
                    }
                ],
            }
        )
    )
    return config


def test_dry_run_json_never_prints_a_url_token(monkeypatch, tmp_path, capsys):
    config = _token_url_config(tmp_path)

    out = _run_cli(
        monkeypatch, capsys, str(config), "--dry-run", "--json", "--no-env-file"
    )

    assert not [word for word in _SENTINELS if word in out]
    assert json.loads(out)["models"][0]["base_url"] == _MASKED_URL


def test_dry_run_receipt_and_verify_output_mask_base_url(monkeypatch, tmp_path, capsys):
    config = _token_url_config(tmp_path)
    receipt = tmp_path / "approval.json"

    written = _run_cli(
        monkeypatch,
        capsys,
        str(config),
        "--dry-run",
        "--no-env-file",
        "--approval-receipt",
        str(receipt),
        "--approval-note",
        "Reviewed.",
        "--approval-expires-at",
        "2099-01-01T00:00:00+00:00",
        "--json",
    )
    verified = _run_cli(
        monkeypatch,
        capsys,
        str(config),
        "--dry-run",
        "--no-env-file",
        "--verify-approval-receipt",
        str(receipt),
        "--json",
    )

    for out in (written, verified):
        assert not [word for word in _SENTINELS if word in out]
        assert json.loads(out)["plan"]["models"][0]["base_url"] == _MASKED_URL
    assert json.loads(verified)["approval_verification"]["state"] == "recorded"


_MOCK_MODELS = [{"provider": "mock", "model": "local", "response": "ok"}]
_ISSUE_SHAPES = {
    "list": ([], "config must be a JSON object"),
    "profiles-object": (
        {"prompt": "hi", "models": _MOCK_MODELS, "profiles": [{"a": 1}]},
        "'profiles'",
    ),
    "presets-int": (
        {"prompt": "hi", "models": _MOCK_MODELS, "presets": 5},
        "'presets'",
    ),
    "models-int": ({"prompt": "hi", "models": 5}, "'models'"),
    "prompt-int": ({"prompt": 5, "models": _MOCK_MODELS}, "'prompt'"),
}


@pytest.mark.parametrize("flag", ["--dry-run", "--doctor"])
@pytest.mark.parametrize("shape", sorted(_ISSUE_SHAPES))
def test_malformed_config_shape_is_a_config_error(
    monkeypatch, tmp_path, capsys, shape, flag
):
    config_data, field = _ISSUE_SHAPES[shape]
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps(config_data))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), flag])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    err = capsys.readouterr().err
    assert exc.value.code == 2
    assert field in err
    assert "Traceback" not in err


@pytest.mark.parametrize("flag", ["--dry-run", "--doctor"])
@pytest.mark.parametrize(
    "config_data",
    [
        "text",
        None,
        5,
        {"prompt": "hi", "models": _MOCK_MODELS, "profiles": 5},
        {"prompt": "hi", "models": _MOCK_MODELS, "profiles": {"a": 1}},
        {"prompt": "hi", "models": _MOCK_MODELS, "presets": None},
        {"prompt": "hi", "models": _MOCK_MODELS, "presets": [5]},
        {"prompt": "hi", "models": []},
        {"prompt": "hi", "models": "x"},
        {"prompts": 5, "models": _MOCK_MODELS},
        {"prompt": "hi", "models": _MOCK_MODELS, "environments": 5},
        {"prompt": "hi", "models": _MOCK_MODELS, "validation": 5},
    ],
)
def test_malformed_config_probe_shapes_never_traceback(
    monkeypatch, tmp_path, capsys, config_data, flag
):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps(config_data))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), flag])

    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code or 0

    assert code in {0, 2}
    assert "Traceback" not in capsys.readouterr().err


def test_environment_overlay_with_malformed_presets_is_a_config_error(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": _MOCK_MODELS,
                "environments": {"ci": {"presets": 5}},
            }
        )
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--env", "ci"]
    )

    with pytest.raises(SystemExit) as exc:
        cli.main()

    err = capsys.readouterr().err
    assert exc.value.code == 2
    assert "'environments.ci.presets' must be a list of strings" in err


@pytest.mark.parametrize(
    "overlay", [{"models": 5}, {"prompt": 5}], ids=["models", "prompt"]
)
def test_environment_overlay_with_numeric_models_or_prompt_is_a_config_error(
    monkeypatch, tmp_path, capsys, overlay
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "models": _MOCK_MODELS,
                "environments": {"ci": overlay},
            }
        )
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--dry-run", "--env", "ci"]
    )

    with pytest.raises(SystemExit) as exc:
        cli.main()

    err = capsys.readouterr().err
    assert exc.value.code == 2
    assert f"'environments.ci.{next(iter(overlay))}' must be" in err
    assert "Traceback" not in err


def _exit_code(monkeypatch, capsys, argv):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    else:
        code = 0
    assert "Traceback" not in capsys.readouterr().err
    return code


def test_numeric_prompt_real_run_is_a_config_error(monkeypatch, tmp_path, capsys):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps({"prompt": 5, "models": _MOCK_MODELS}))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--no-save"])

    with pytest.raises(SystemExit) as exc:
        cli.main()

    err = capsys.readouterr().err
    assert exc.value.code == 2
    assert "'prompt'" in err
    assert "Traceback" not in err


def test_numeric_prompt_with_selected_tests_is_a_config_error(
    monkeypatch, tmp_path, capsys
):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps({"prompt": 5, "models": _MOCK_MODELS}))

    code = _exit_code(
        monkeypatch,
        capsys,
        [str(config), "--tests", "structured-output-check", "--dry-run"],
    )

    assert code == 2


@pytest.mark.parametrize("extra", [{"prompt": "hi"}, {"prompt": ""}], ids=str)
def test_string_and_empty_prompt_still_dry_run(monkeypatch, tmp_path, capsys, extra):
    config = tmp_path / "benchmark.json"
    config.write_text(json.dumps({"models": _MOCK_MODELS, **extra}))
    monkeypatch.setattr(sys, "argv", ["llm-preflight", str(config), "--dry-run"])

    cli.main()

    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize("flags", [["--dry-run"], []])
@pytest.mark.parametrize("presets", [5, True])
def test_prompt_selected_with_numeric_presets_is_a_config_error(
    monkeypatch, tmp_path, capsys, presets, flags
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "models": _MOCK_MODELS,
                "prompts": [{"name": "a", "prompt": "x", "presets": presets}],
            }
        )
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(config), "--prompt", "a", *flags]
    )

    with pytest.raises(SystemExit) as exc:
        cli.main()

    err = capsys.readouterr().err
    assert exc.value.code == 2
    assert "'prompts[0].presets' must be" in err
    assert "Traceback" not in err


def test_dry_run_request_cap_breach_exits_like_live_run(monkeypatch, tmp_path, capsys):
    config = _capped_config(tmp_path)
    live = _cap_cli(
        monkeypatch, capsys, str(config), "--no-env-file", "--output-dir", str(tmp_path)
    )
    dry = _cap_cli(monkeypatch, capsys, str(config), "--dry-run", "--no-env-file")
    assert live[0] == dry[0] == 2
    assert "possible requests 6 exceed max_requests 1" in live[2]
    assert dry[2] == live[2]
    assert "Requests: 3 nominal; up to 6 with 2 attempts" in dry[1]


def test_dry_run_json_and_text_show_budget_limits(monkeypatch, tmp_path, capsys):
    within = _capped_config(
        tmp_path,
        max_requests=6,
        max_estimated_cost_usd=0.5,
        models=[
            {
                "provider": "mock",
                "model": "m",
                "response": "ok",
                "input_cost_per_million": 1,
                "output_cost_per_million": 1,
            }
        ],
    )
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", str(within), "--dry-run", "--no-env-file"]
    )
    cli.main()
    text = capsys.readouterr().out
    assert "Limits: max_requests 6; max_estimated_cost_usd $0.500000" in text
    assert "Limit breach" not in text
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(within), "--dry-run", "--json", "--no-env-file"],
    )
    cli.main()
    assert json.loads(capsys.readouterr().out)["budget_limits"] == {
        "max_requests": 6,
        "max_estimated_cost_usd": 0.5,
        "violations": [],
    }
    code, out, _err = _cap_cli(
        monkeypatch,
        capsys,
        str(_capped_config(tmp_path)),
        "--dry-run",
        "--json",
        "--no-env-file",
    )
    assert code == 2
    assert json.loads(out)["budget_limits"]["violations"] == [
        "possible requests 6 exceed max_requests 1"
    ]


def test_dry_run_require_current_pricing_unpriced_exits_like_live_run(
    monkeypatch, tmp_path, capsys
):
    config = _capped_config(
        tmp_path,
        max_requests=6,
        require_current_pricing=True,
        models=[
            {
                "provider": "openai_compatible",
                "model": "unpriced",
                "base_url": "https://api.example.com/v1",
            }
        ],
    )
    live = _cap_cli(
        monkeypatch, capsys, str(config), "--no-env-file", "--output-dir", str(tmp_path)
    )
    dry = _cap_cli(monkeypatch, capsys, str(config), "--dry-run", "--no-env-file")
    assert live[0] == dry[0] == 2
    assert "pricing coverage is incomplete" in live[2]
    assert dry[2] == live[2]
    assert "Limit breach: pricing coverage is incomplete" in dry[1]


@pytest.mark.parametrize(
    "example",
    [
        "examples/vision/gemini-image-to-text.json",
        "examples/vision/qwen-vl-model-studio.json",
        "examples/project-integration/support-routing.json",
    ],
)
def test_shipped_request_cap_examples_dry_run_exit_0(monkeypatch, capsys, example):
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", example, "--dry-run", "--json", "--no-env-file"]
    )
    cli.main()
    limits = json.loads(capsys.readouterr().out)["budget_limits"]
    assert limits["max_requests"] == 1
    assert limits["violations"] == []


@pytest.mark.parametrize("key", ["max_requests", "max_estimated_cost_usd"])
@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), pytest.param(10**400, id="huge-int")]
)
def test_dry_run_rejects_a_non_finite_cap_like_the_live_run(
    monkeypatch, tmp_path, capsys, key, value
):
    config = _capped_config(tmp_path, **{key: value})
    live = _cap_cli(
        monkeypatch, capsys, str(config), "--no-env-file", "--output-dir", str(tmp_path)
    )
    dry = _cap_cli(
        monkeypatch, capsys, str(config), "--dry-run", "--json", "--no-env-file"
    )
    assert live[0] == dry[0] == 2
    assert key in dry[2] and "must be" in dry[2]
    assert dry[2] == live[2]
    assert dry[1] == ""


def test_dry_run_text_flags_the_breach(monkeypatch, tmp_path, capsys):
    _code, out, _err = _cap_cli(
        monkeypatch, capsys, str(_capped_config(tmp_path)), "--dry-run", "--no-env-file"
    )
    assert "Limits: max_requests 1" in out
    assert "Limit breach: possible requests 6 exceed max_requests 1" in out


def test_dry_run_breach_writes_no_approval_receipt(monkeypatch, tmp_path, capsys):
    receipt = tmp_path / "receipt.json"
    code, _out, err = _cap_cli(
        monkeypatch,
        capsys,
        str(_capped_config(tmp_path)),
        "--dry-run",
        "--no-env-file",
        "--approval-receipt",
        str(receipt),
        "--approval-note",
        "checked",
        "--approval-expires-at",
        "2099-01-01T00:00:00+00:00",
    )
    assert code == 2
    assert "exceed max_requests 1" in err
    assert not receipt.exists()


def test_dry_run_within_limits_still_writes_the_receipt(monkeypatch, tmp_path, capsys):
    receipt = tmp_path / "receipt.json"
    config = _capped_config(tmp_path, max_requests=6)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "llm-preflight",
            str(config),
            "--dry-run",
            "--no-env-file",
            "--approval-receipt",
            str(receipt),
            "--approval-note",
            "checked",
            "--approval-expires-at",
            "2099-01-01T00:00:00+00:00",
        ],
    )
    cli.main()
    assert receipt.exists()


_ALIAS_TABLE = {
    ("anthropic", "claude-opus-4-1-20250805"): {
        "status": "retired",
        "retirement_date": "2026-08-05",
        "replacement": "claude-opus-new",
        "as_of": "2026-10-01",
        "source_url": _RETIREMENT_URL,
    },
    ("openai", "gpt-5-2025-08-07"): {
        "status": "deprecated",
        "retirement_date": "2026-12-11",
        "as_of": "2026-10-01",
        "source_url": _RETIREMENT_URL,
    },
    ("openai", "gpt-new"): {
        "status": "active",
        "as_of": "2026-10-01",
        "source_url": _RETIREMENT_URL,
    },
}


@pytest.fixture
def alias_table(monkeypatch):
    monkeypatch.setattr(_retirements, "PUBLIC_RETIREMENTS", _ALIAS_TABLE)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: _date(2026, 10, 9))


def _audit_ci(monkeypatch, capsys, tmp_path, source):
    (tmp_path / "app.py").write_text(source)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )
    code = 0
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    return code, _without_data_age(capsys.readouterr().out.splitlines())


def test_audit_source_ci_alias_of_retired_model_exits_1(
    monkeypatch, tmp_path, capsys, alias_table
):
    code, lines = _audit_ci(
        monkeypatch, capsys, tmp_path, 'MODEL = "claude-opus-4-1"\n'
    )
    assert code == 1
    assert lines[1] == "Exit 1 (--ci): a referenced model is retired."
    assert any(
        line.startswith(
            "  claude-opus-4-1 (1 reference) — retired 2026-08-05, replacement "
            "claude-opus-new (no retirement row, not verified) "
            "(alias of claude-opus-4-1-20250805)"
        )
        for line in lines
    )


def test_audit_source_ci_unknown_ids_exit_line_says_no_snapshot_finding(
    monkeypatch, tmp_path, capsys, alias_table
):
    code, lines = _audit_ci(
        monkeypatch, capsys, tmp_path, 'a = "gpt-new"\nb = "gpt-mystery"\n'
    )
    assert code == 0
    assert lines[1] == (
        "Exit 0 (--ci): no referenced model has a retirement finding in the "
        "snapshot; 1 reference has no snapshot row and is not verified."
    )


def test_audit_source_ci_failing_exit_line_still_counts_unknown_ids(
    monkeypatch, tmp_path, capsys, alias_table
):
    code, lines = _audit_ci(
        monkeypatch,
        capsys,
        tmp_path,
        'a = "claude-opus-4-1-20250805"\nb = "gpt-mystery"\n',
    )
    assert code == 1
    assert "1 reference has no snapshot row and is not verified." in lines[1]


def test_audit_source_ci_unmapped_alias_exits_3(
    monkeypatch, tmp_path, capsys, alias_table
):
    code, lines = _audit_ci(monkeypatch, capsys, tmp_path, 'a = "gpt-5"\n')
    assert code == 3
    assert lines[0].endswith(
        "0 retired, 0 retiring or stale, 0 unknown, 1 alias unmapped."
    )
    assert lines[1] == "Exit 3 (--ci): 1 alias could not be mapped to a snapshot row."
    assert "Alias not mapped:" in lines
    assert any("alias_unmapped (candidates: gpt-5-2025-08-07)" in x for x in lines)
    assert not any("Pricing unknown, no retirement finding" in x for x in lines)


def test_dry_run_ci_text_names_the_unmapped_alias(
    monkeypatch, tmp_path, capsys, alias_table
):
    config = _dry_run_config(tmp_path, "gpt-5")
    code, out, _err = _cap_cli(
        monkeypatch, capsys, str(config), "--dry-run", "--ci", "--no-env-file"
    )
    assert code == 3
    assert (
        "Retirements: 0 retired; 0 retiring or stale; 0 unknown; 1 alias unmapped."
        in out
    )
    assert "- openai/gpt-5: alias_unmapped" in out
    assert "gpt-5-2025-08-07" in out


def test_doctor_ci_text_names_the_unmapped_alias(
    monkeypatch, tmp_path, capsys, alias_table
):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = _doctor_config(tmp_path, "gpt-5")
    code, out, _err = _cap_cli(
        monkeypatch, capsys, str(config), "--doctor", "--ci", "--no-env-file"
    )
    assert code == 3
    assert "Doctor: ok" in out
    assert "- warning: gpt-5: alias without a safe mapping" in out
    assert "gpt-5-2025-08-07" in out


def test_audit_source_ci_only_unmapped_alias_exit_line_has_no_retiring_clause(
    monkeypatch, tmp_path, capsys, alias_table
):
    code, lines = _audit_ci(monkeypatch, capsys, tmp_path, 'a = "gpt-5"\n')
    assert code == 3
    assert lines[1] == ("Exit 3 (--ci): 1 alias could not be mapped to a snapshot row.")


@pytest.mark.parametrize(
    ("provider", "model", "code"),
    [("anthropic", "claude-opus-4-1", 1), ("openai", "gpt-5", 3)],
)
def test_dry_run_ci_alias_exits_on_the_snapshot_verdict(
    monkeypatch, tmp_path, alias_table, provider, model, code
):
    config = tmp_path / "benchmark.json"
    config.write_text(
        json.dumps(
            {
                "prompt": "hi",
                "repetitions": 1,
                "warmups": 0,
                "models": [{"provider": provider, "model": model}],
            }
        )
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--dry-run", "--ci", "--no-env-file"],
    )
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == code


def test_audit_source_ci_retiring_model_and_unmapped_alias_name_both(
    monkeypatch, tmp_path, capsys, alias_table
):
    table = {
        **_ALIAS_TABLE,
        ("openai", "gpt-soon"): {
            "status": "deprecated",
            "retirement_date": "2027-04-01",
            "as_of": "2026-10-01",
            "source_url": _RETIREMENT_URL,
        },
    }
    monkeypatch.setattr(_retirements, "PUBLIC_RETIREMENTS", table)
    code, lines = _audit_ci(
        monkeypatch, capsys, tmp_path, 'a = "gpt-5"\nb = "gpt-soon"\n'
    )
    assert code == 3
    assert lines[1] == (
        "Exit 3 (--ci): a referenced model is retiring or its snapshot row is "
        "stale; 1 alias could not be mapped to a snapshot row."
    )


def test_audit_source_counts_agree_in_summary_footer_coverage_and_exit_line(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "c.yaml").write_text(
        "model: gpt-5.4-mini\nb_model: zeta-1\nc_model: zeta-2\n"
        "d_model: ${NAME}\ne_model: local\n"
    )

    lines = _audit_text(monkeypatch, capsys, tmp_path, "--ci")

    assert "3 model references" in lines[0] and "3 unknown" in lines[0]
    assert lines[1] == (
        "Exit 0 (--ci): no referenced model has a retirement finding in the "
        "snapshot; 3 references have no snapshot row and are not verified; "
        "1 runtime-built reference is not verified."
    )
    assert lines[3] == (
        "Coverage: 3 model references found, 3 unknown, 1 runtime-built, 1 skipped."
    )
    assert lines[-1] == (
        "Unknown (no data): 3 references, 2 also without a bundled price "
        "— use --all to list them."
    )

    lines = _audit_text(monkeypatch, capsys, tmp_path, "--all")

    assert lines[lines.index("Runtime-built:") + 1] == "    c.yaml:4"
    assert lines[lines.index("Skipped:") + 1] == "    c.yaml:5"


def test_audit_source_lists_active_unpriced_ids_on_their_own_line(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "app.py").write_text('a = "gpt-new"\n')

    lines = _audit_text(monkeypatch, capsys, tmp_path)

    assert lines[-1] == (
        "Pricing unknown, no retirement finding: 1 reference to 1 model ID "
        "— use --all to list them."
    )


def test_audit_source_newly_found_retired_id_exits_1(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "c.yaml").write_text("DEFAULT_MODEL: gpt-gone\n")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 1


def test_audit_source_runtime_built_and_skipped_keep_exit_0(
    monkeypatch, tmp_path, capsys, retirement_table
):
    (tmp_path / "c.yaml").write_text("model: ${NAME}\nfallback_model: local\n")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    cli.main()

    assert "Decision: none" in capsys.readouterr().out
