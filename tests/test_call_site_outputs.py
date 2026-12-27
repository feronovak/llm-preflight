"""Calls to change, as `migrate`, `migrate_plan` and `retirement-pr` report them."""

import json
import os
import subprocess
import sys
from datetime import date

import pytest

from llm_preflight import cli, mcp, migrate, retirements

TODAY = date(2026, 12, 24)
URL = "https://example.test/deprecations"
OLD = "claude-old"
NEW = "claude-sonnet-5-6"
# Nothing to change: `claude-old` has no known default, so `thinking` is set.
CLEAN = "max_tokens=9, thinking={'type': 'adaptive'}"


def _row(status, replacement=None, as_of="2026-12-20", **extra):
    row = {"status": status, "as_of": as_of, "source_url": URL, **extra}
    return {**row, "replacement": replacement} if replacement else row


@pytest.fixture(autouse=True)
def rows(monkeypatch):
    table = {
        ("anthropic", OLD): _row("retired", NEW, retirement_date="2026-10-01"),
        ("anthropic", "claude-gone"): _row("retired", retirement_date="2026-10-01"),
        ("anthropic", NEW): _row("active"),
        ("anthropic", "claude-quiet"): _row("active", as_of="2026-10-01"),
    }
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", table)
    monkeypatch.setattr("llm_preflight.retirements.today_utc", lambda: TODAY)
    monkeypatch.setattr(retirements, "today_utc", lambda: TODAY)
    return table


def _call(model, extra="temperature=0"):
    return f"client.messages.create(model={model!r}, messages=[], {extra})\n"


def _project(root, *calls, models=(OLD,)):
    root.mkdir(exist_ok=True)
    (root / "app.py").write_text("import anthropic\n" + "".join(calls))
    config = {
        "name": "bench",
        "prompt": "hi",
        "models": [{"provider": "anthropic", "model": m} for m in models],
    }
    (root / "bench.json").write_text(json.dumps(config))
    return root


def _cli(monkeypatch, capsys, *arguments):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *map(str, arguments)])
    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr()
    return code, out.out, out.err


def _migrate(monkeypatch, capsys, root, *flags):
    code, out, err = _cli(
        monkeypatch, capsys, "migrate", root / "bench.json", "--json", *flags
    )
    assert code == 0, err
    return json.loads(out)


def _listed(report):
    return [(site["line"], site["result"]) for site in report["call_sites"]]


# migrate


def test_migrate_lists_calls_for_replaced_models_only(tmp_path, monkeypatch, capsys):
    root = _project(
        tmp_path / "p",
        _call(OLD),
        _call(NEW),
        _call("claude-gone"),
        _call(OLD, CLEAN),
        models=(OLD, "claude-gone"),
    )

    report = _migrate(monkeypatch, capsys, root, "--source", root)

    assert _listed(report) == [(2, "still_breaks"), (5, "swap_only")]


def test_migrate_decision_ignores_call_findings(tmp_path, monkeypatch, capsys):
    broken = _project(tmp_path / "a", _call(OLD))
    clean = _project(tmp_path / "b", _call(OLD, CLEAN))

    reports = [
        _migrate(monkeypatch, capsys, root, "--source", root)
        for root in (broken, clean)
    ]

    assert reports[0]["decision"] == reports[1]["decision"] == "fail"


def test_migrate_text_names_the_calls_to_change(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path / "p", _call(OLD))

    _, out, _ = _cli(
        monkeypatch, capsys, "migrate", root / "bench.json", "--source", root
    )

    assert "Calls to change: 1 uses a replaced model; 1 still breaks" in out
    assert "app.py:2" in out
    assert "sampling_parameters" in out


def test_migrate_warns_about_calls_it_cannot_place(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path / "p", "client.messages.create(model=name)\n")
    (root / "broken.py").write_text("client.messages.create(model='x'\n")

    report = _migrate(monkeypatch, capsys, root, "--source", root)

    warnings = " ".join(report["warnings"])
    assert report["call_sites"] == []
    assert "1 call with a model that cannot be read" in warnings
    assert "1 Python file that does not parse" in warnings


def test_migrate_scans_the_current_git_work_tree(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path / "p", _call(OLD))
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    monkeypatch.chdir(root)

    report = _migrate(monkeypatch, capsys, root)

    assert _listed(report) == [(2, "still_breaks")]


def test_migrate_outside_git_scans_nothing_and_says_how(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path / "p", _call(OLD))
    monkeypatch.chdir(root)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    report = _migrate(monkeypatch, capsys, root)

    assert report["call_sites"] is None
    assert any("--source" in step for step in report["next_steps"])


def test_migrate_run_does_not_scan_source(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path / "p", _call(OLD))
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    monkeypatch.chdir(root)

    output = root / "candidate.json"
    _cli(monkeypatch, capsys, "migrate", "bench.json", "--output", output)

    def refuse(*args, **kwargs):
        raise AssertionError("the paid path must not scan")

    monkeypatch.setattr(migrate, "scan_source", refuse)

    report = _migrate(
        monkeypatch,
        capsys,
        root,
        "--output",
        output,
        "--verify-approval-receipt",
        root / "none.json",
    )

    assert report["call_sites"] is None
    assert not any("--source" in step for step in report["next_steps"])


@pytest.mark.parametrize(
    "flags", [["--run"], ["--verify-approval-receipt", "receipt.json"]]
)
def test_migrate_refuses_source_with_the_paid_path(
    tmp_path, monkeypatch, capsys, flags
):
    root = _project(tmp_path / "p", _call(OLD))

    code, _, err = _cli(
        monkeypatch,
        capsys,
        *("migrate", root / "bench.json", "--output", root / "c.json"),
        *("--source", root, *flags),
    )

    assert code == 2
    assert "--source" in err


# MCP


def _plan(root):
    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "migrate_plan", "arguments": {"config": "bench.json"}},
        },
        root,
    )
    return response["result"]["structuredContent"]


def test_migrate_plan_scans_the_workspace(tmp_path):
    root = _project(tmp_path / "p", _call(OLD))

    assert _listed(_plan(root)) == [(2, "still_breaks")]


def test_migrate_plan_caps_the_calls_worst_first(tmp_path):
    clean = [_call(OLD, "max_tokens=9")] * 30
    root = _project(tmp_path / "p", *clean, _call(OLD))

    content = _plan(root)

    assert len(content["call_sites"]) == 25
    assert content["call_sites"][0]["result"] == "still_breaks"
    assert any("6 more calls" in warning for warning in content["warnings"])


# retirement-pr


def _fix(monkeypatch, capsys, root, config=False):
    body = root.parent / "body.md"
    contract = ("--config", root / "bench.json") if config else ()
    code, out, err = _cli(
        monkeypatch,
        capsys,
        *("retirement-pr", "--source", root, "--body", body, "--json", *contract),
        "--allow-dirty",
    )
    assert code == 0, err
    return json.loads(out), body.read_text()


def test_fix_pr_body_names_calls_that_still_break(tmp_path, monkeypatch, capsys):
    root = _project(
        tmp_path / "p",
        _call(OLD),
        _call(NEW),
        _call(OLD, "thinking={'type': mode}"),
    )

    result, body = _fix(monkeypatch, capsys, root)

    head = body.split("| Path | Old | New |")[0]
    assert "Calls that still break after this swap" in head
    assert "| `app.py:2` | sampling_parameters (temperature) |" in head
    # A call already on the new model is not broken by this swap.
    assert "app.py:3" not in body
    assert "1 other call with a swapped model needs review" in head
    assert [site["line"] for site in result["call_sites"]] == [2, 4]


def test_fix_pr_lists_at_most_25_rows(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path / "p", *[_call(OLD)] * 30)

    _, body = _fix(monkeypatch, capsys, root)

    assert body.count("sampling_parameters (temperature)") == 25
    assert "5 more" in body


def test_fix_pr_verdict_and_approval_line_are_unchanged(tmp_path, monkeypatch, capsys):
    broken = _project(tmp_path / "a", _call(OLD))
    clean = _project(tmp_path / "b", _call(OLD, CLEAN))

    results = [_fix(monkeypatch, capsys, root) for root in (broken, clean)]

    first, second = (result for result, _ in results)
    for key in ("decision", "reason", "stage", "approval_line", "pr"):
        assert first[key] == second[key]
    assert "still break" not in results[1][1]


# PREFL-1177 and PREFL-1186


def test_a_breaking_call_keeps_the_stale_row_warning(tmp_path, monkeypatch, capsys):
    quiet = _call("claude-quiet", "max_tokens=9")
    root = _project(tmp_path / "p", _call(NEW), quiet, models=(NEW,))

    code, out, _ = _cli(
        monkeypatch,
        capsys,
        *("--audit-source", root, "--ci", "--fail-on-call-sites"),
    )

    (line,) = [line for line in out.splitlines() if line.startswith("Exit ")]
    assert code == 1
    assert "still breaks" in line
    assert "stale snapshot row" in line


def _overlay(root, temperature):
    entry = {
        "accepts": {"temperature": temperature, "top_p": [], "top_k": []},
        "source_url": URL,
    }
    document = {
        "schema_version": 1,
        "behaviours": {
            "anthropic": {NEW: {"as_of": "2026-12-20", "sampling_parameters": entry}}
        },
    }
    (root / "rows.json").write_text(json.dumps(document))
    return root / "rows.json"


@pytest.mark.parametrize("model", [NEW, OLD])
def test_text_output_names_the_overlay_that_judged_a_call(
    tmp_path, monkeypatch, capsys, model
):
    root = _project(tmp_path / "p", _call(model))
    rows_file = _overlay(tmp_path, [0])

    _, out, _ = _cli(
        monkeypatch, capsys, "--audit-source", root, "--models-data", rows_file
    )

    assert "Overlay: " in out
    assert "rows.json" in out.split("Calls: ")[1]


def test_overlay_line_names_rows_used_for_an_unreadable_model(
    tmp_path, monkeypatch, capsys
):
    call = "client.messages.create(model=m, messages=[], temperature=0)\n"
    root = _project(tmp_path / "p", call, models=("claude-quiet",))
    rows_file = _overlay(tmp_path, [0])

    _, out, _ = _cli(
        monkeypatch, capsys, "--audit-source", root, "--models-data", rows_file
    )

    assert "Overlay: " in out
    assert "judged 1 call" in out


def test_migrate_text_names_the_overlay_too(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path / "p", _call(OLD))
    rows_file = _overlay(tmp_path, [0])

    _, out, _ = _cli(
        monkeypatch,
        capsys,
        *("migrate", root / "bench.json", "--source", root),
        *("--models-data", rows_file),
    )

    assert "rows.json" in out.split("Calls to change: ")[1]


def test_no_overlay_line_when_no_call_used_one(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path / "p", _call("claude-quiet"))
    rows_file = _overlay(tmp_path, [0])

    _, out, _ = _cli(
        monkeypatch, capsys, "--audit-source", root, "--models-data", rows_file
    )

    assert "Overlay: " not in out


def test_text_lists_every_call_with_a_finding_breaking_first(
    tmp_path, monkeypatch, capsys
):
    unread = "client.messages.create(model=s.M, messages=[], temperature=0)\n"
    quiet = "client.messages.create(model=s.M, messages=[])\n"
    root = _project(tmp_path / "p", unread, quiet, _call(NEW), models=(NEW,))

    _, out, _ = _cli(monkeypatch, capsys, "--audit-source", root)

    listed = out.split("Calls with findings:")[1]
    assert listed.index("app.py:4") < listed.index("app.py:2")
    assert "app.py:3" not in listed
    assert "1 more call — use --all" in listed


# Calls the check cannot place are counted, never dropped.

MODULE_CONSTANT = (
    f"MODEL = {OLD!r}\n\n\ndef ask():\n"
    "    return client.messages.create(model=MODEL, messages=[], temperature=0)\n"
)


def test_fix_pr_says_how_many_calls_it_could_not_place(tmp_path, monkeypatch, capsys):
    unplaced = MODULE_CONSTANT.replace("model=MODEL", "model=settings.MODEL")
    root = _project(tmp_path / "p", unplaced)
    (root / "broken.py").write_text("client.messages.create(model='x'\n")

    result, body = _fix(monkeypatch, capsys, root)

    head = body.split("| Path | Old | New |")[0]
    for text in (head, result["call_sites_note"]):
        assert "1 call with a model that cannot be read" in text
        assert "1 Python file that does not parse" in text


def test_fix_pr_has_no_note_when_every_call_is_placed(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path / "p", _call(OLD))

    # The contract itself is the one reference that needs no call.
    result, body = _fix(monkeypatch, capsys, root, config=True)

    assert result["call_sites_note"] is None
    assert "cannot be read" not in body


def test_fix_pr_note_names_a_folder_it_could_not_open(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path / "p", _call(OLD))
    closed = root / "closed"
    closed.mkdir()
    closed.chmod(0)
    try:
        if os.access(closed, os.R_OK):
            pytest.skip("this user can read a folder without permission")
        result, _body = _fix(monkeypatch, capsys, root)
    finally:
        closed.chmod(0o755)

    assert (
        "1 file or folder that could not be opened or read as UTF-8 text"
        in result["call_sites_note"]
    )


def test_migrate_counts_an_unreadable_call_without_a_behaviour_row(
    tmp_path, monkeypatch, capsys
):
    root = _project(
        tmp_path / "p",
        "client.messages.create(model=s.MODEL, messages=[])\n",
        models=("claude-house-1",),
    )
    retired = _row("retired", "claude-house-2", retirement_date="2026-10-01")
    document = {
        "schema_version": 1,
        "retirements": {
            "anthropic": {
                "claude-house-1": retired,
                "claude-house-2": _row("active"),
            }
        },
    }
    (tmp_path / "house.json").write_text(json.dumps(document))
    # The scan has to name the replacement, which takes a reference to the ID.
    (root / "settings.py").write_text('MODEL = "claude-house-1"\n')

    report = _migrate(
        monkeypatch,
        capsys,
        root,
        *("--source", root, "--models-data", tmp_path / "house.json"),
    )

    assert report["call_sites"] == []
    assert "1 call with a model that cannot be read" in " ".join(report["warnings"])


def test_migrate_text_says_that_no_source_was_scanned(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path / "p", _call(OLD))
    monkeypatch.chdir(root)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    _, out, _ = _cli(monkeypatch, capsys, "migrate", "bench.json")

    assert "Calls to change: not checked" in out
    assert "--source" in out


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_the_stale_warning_offers_no_flag_that_cannot_change_the_exit(
    tmp_path, monkeypatch, capsys, flags
):
    quiet = _call("claude-quiet", "max_tokens=9")
    root = _project(tmp_path / "p", _call(NEW), quiet, models=(NEW,))

    code, out, err = _cli(
        monkeypatch,
        capsys,
        *("--audit-source", root, "--ci", "--fail-on-call-sites", *flags),
    )

    assert code == 1
    assert "stale snapshot row" in out + err
    assert "--require-fresh-data" not in out + err


def test_migrate_plan_orders_a_short_list_worst_first(tmp_path):
    root = _project(tmp_path / "p", _call(OLD, CLEAN), _call(OLD))

    assert _listed(_plan(root)) == [(3, "still_breaks"), (2, "swap_only")]


# The check reads one SDK in one language; every other use must say so.

OTHER_USES = {
    "openai in python": (
        "openai",
        "gpt-old",
        "app.py",
        "client.chat.completions.create(model='gpt-old', temperature=0)\n",
    ),
    "anthropic in typescript": (
        "anthropic",
        OLD,
        "app.ts",
        f"client.messages.create({{model: '{OLD}', temperature: 0}});\n",
    ),
}


def _other_project(root, rows, use):
    provider, model, name, source = OTHER_USES[use]
    rows[("openai", "gpt-old")] = _row(
        "retired", "gpt-new", retirement_date="2026-10-01"
    )
    rows[("openai", "gpt-new")] = _row("active")
    root.mkdir()
    (root / name).write_text(source)
    config = {
        "name": "bench",
        "prompt": "hi",
        "models": [{"provider": provider, "model": model}],
    }
    (root / "bench.json").write_text(json.dumps(config))
    return root


NOT_CHECKED = "1 reference to a replaced model that no listed call covers"


@pytest.mark.parametrize("use", OTHER_USES)
def test_migrate_counts_a_use_it_cannot_check(tmp_path, monkeypatch, capsys, rows, use):
    root = _other_project(tmp_path / "p", rows, use)

    report = _migrate(monkeypatch, capsys, root, "--source", root)
    _, out, _ = _cli(
        monkeypatch, capsys, "migrate", root / "bench.json", "--source", root
    )

    assert report["call_sites"] == []
    assert NOT_CHECKED in " ".join(report["warnings"])
    assert NOT_CHECKED in out
    assert "Anthropic Messages calls in Python" in out.split("Calls to change: ")[1]
    assert NOT_CHECKED in " ".join(_plan(root)["warnings"])


@pytest.mark.parametrize("use", OTHER_USES)
def test_fix_pr_counts_a_swap_it_cannot_check(tmp_path, monkeypatch, capsys, rows, use):
    root = _other_project(tmp_path / "p", rows, use)

    result, body = _fix(monkeypatch, capsys, root, config=True)

    assert result["call_sites"] == []
    assert NOT_CHECKED in result["call_sites_note"]
    assert NOT_CHECKED in body.split("| Path | Old | New |")[0]


@pytest.mark.parametrize(
    "extra",
    [
        f"def ask():\n    model = {OLD!r}\n    client.messages.create(model=model)\n",
        f"client.messages.create(\n    messages=[],\n    model={OLD!r},\n)\n",
        f"client.messages.create(**{{'model': {OLD!r}}})\n",
    ],
)
def test_a_listed_call_covers_the_line_that_names_its_model(
    tmp_path, monkeypatch, capsys, extra
):
    root = _project(tmp_path / "p", extra)

    report = _migrate(monkeypatch, capsys, root, "--source", root)

    assert len(report["call_sites"]) == 1
    assert report["warnings"] == []


def test_migrate_names_what_it_scanned(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path / "p", _call(NEW))

    report = _migrate(monkeypatch, capsys, root, "--source", root)
    _, out, _ = _cli(
        monkeypatch, capsys, "migrate", root / "bench.json", "--source", root
    )

    assert report["call_sites_scan"] == {"path": str(root), "files_scanned": 2}
    assert f"under {root} (2 files read)" in out


def test_migrate_that_reads_no_file_has_checked_nothing(tmp_path, monkeypatch, capsys):
    root = _project(tmp_path / "p", _call(OLD))
    empty = tmp_path / "empty"
    empty.mkdir()

    report = _migrate(monkeypatch, capsys, root, "--source", empty)
    _, out, _ = _cli(
        monkeypatch, capsys, "migrate", root / "bench.json", "--source", empty
    )

    assert report["call_sites"] is None
    assert not any("--source" in step for step in report["next_steps"])
    assert "Calls to change: not checked; no source file was read" in out
    assert "none found" not in out


@pytest.mark.parametrize("layout", ["ignored by git", "in a skipped directory"])
def test_migrate_plan_still_reports_when_no_source_file_is_read(tmp_path, layout):
    root = tmp_path / "p"
    root.mkdir()
    config = {
        "name": "bench",
        "prompt": "hi",
        "models": [{"provider": "anthropic", "model": OLD}],
    }
    if layout == "ignored by git":
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / ".gitignore").write_text("bench.json\n.gitignore\n")
        (root / "main.go").write_text("package main\n")
        name = "bench.json"
    else:
        (root / "results").mkdir()
        name = "results/bench.json"
    (root / name).write_text(json.dumps(config))

    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "migrate_plan", "arguments": {"config": name}},
        },
        root,
    )["result"]

    assert not response.get("isError"), response["content"]
    content = response["structuredContent"]
    assert content["decision"] == "fail"
    assert content["call_sites"] is None
    assert content["call_sites_scan"]["files_scanned"] == 0
    assert "calls were not checked" in " ".join(content["warnings"])


def test_migrate_lists_calls_when_the_replacement_is_in_the_config(
    tmp_path, monkeypatch, capsys
):
    root = _project(tmp_path / "p", _call(OLD), models=(OLD, NEW))

    report = _migrate(monkeypatch, capsys, root, "--source", root)

    assert report["models"][0]["outcome"] == "replacement_in_config"
    assert _listed(report) == [(2, "still_breaks")]


def test_fix_pr_leaves_out_a_call_in_a_file_without_the_swap(
    tmp_path, monkeypatch, capsys
):
    root = _project(tmp_path / "p", _call(OLD))
    joined = "client.messages.create(model='claude-' 'old', temperature=0)\n"
    (root / "other.py").write_text("import anthropic\n" + joined)

    result, body = _fix(monkeypatch, capsys, root)

    assert [site["path"] for site in result["call_sites"]] == ["app.py"]
    assert "| `other.py:2` |" not in body


def test_fix_pr_table_leaves_out_a_call_that_only_may_break(
    tmp_path, monkeypatch, capsys
):
    root = _project(tmp_path / "p", _call(OLD, "temperature=1"))

    result, body = _fix(monkeypatch, capsys, root)

    assert [site["result"] for site in result["call_sites"]] == ["needs_review"]
    assert "Calls that still break after this swap" not in body


# A module constant that another file changes.


def _changed_constant(root):
    ask = (
        "MODEL = 'claude-old'\ndef ask():\n"
        "    client.messages.create(model=MODEL, messages=[], temperature=0)\n"
    )
    project = _project(root, ask)
    (project / "other.py").write_text("import app\napp.MODEL = 'x'\n")
    return project


def test_migrate_counts_a_constant_another_file_changes_as_unread(
    tmp_path, monkeypatch, capsys
):
    root = _changed_constant(tmp_path / "p")

    report = _migrate(monkeypatch, capsys, root, "--source", root)

    assert report["call_sites"] == []
    assert "1 call with a model that cannot be read" in " ".join(report["warnings"])


def test_migrate_plan_does_not_list_a_constant_another_file_changes(tmp_path):
    content = _plan(_changed_constant(tmp_path / "p"))

    assert content["call_sites"] == []


@pytest.mark.parametrize("flags", [(), ("--json",)], ids=["text", "json"])
def test_migrate_masks_a_credential_shaped_source_path(
    tmp_path, monkeypatch, capsys, flags
):
    name = "sk-" + "abcdefghijklmnop123"  # in parts, for the secret scan
    root = _project(tmp_path / name, _call(OLD))
    arguments = ("migrate", root / "bench.json", "--source", root, *flags)

    code, out, err = _cli(monkeypatch, capsys, *arguments)

    assert code == 0, err
    assert name not in out + err
    if flags:
        # The config inside --source is still not counted as an unplaced call.
        assert not any("not listed" in item for item in json.loads(out)["warnings"])
