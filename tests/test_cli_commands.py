"""What every command does the same way: interrupts, unreadable JSON, packaging."""

import ast
import importlib
import json
import re
import sys
from fnmatch import fnmatch
from pathlib import Path

import pytest

from llm_preflight import cli
from llm_preflight.commands import catalog as catalog_commands

ROOT = Path(__file__).parents[1]
ARTIFACTS = "Benchmark cancelled; no artifacts saved."
CATALOG = {"_catalog_main", "_models_main", "_watch_new_main", "_approve_model_main"}

# The arguments that reach a command, the function they run, and what Ctrl-C prints.
INTERRUPTS = (
    (["config.json"], "load_config", ARTIFACTS),
    (
        ["init"],
        "llm_preflight.commands.init._init_main",
        "Setup cancelled; no artifacts saved.",
    ),
    (
        ["catalog", "init"],
        "_catalog_main",
        "Catalog setup cancelled; no files changed.",
    ),
    (["catalog", "refresh"], "_catalog_main", ARTIFACTS),
    (["models"], "_models_main", ARTIFACTS),
    (["migrate"], "llm_preflight.commands.migrate._migrate_main", ARTIFACTS),
    (["report"], "llm_preflight.commands.report._report_main", "Cancelled."),
    (["attest"], "llm_preflight.commands.attest._attest_main", "Cancelled."),
    (["verify"], "llm_preflight.commands.verify._verify_main", "Cancelled."),
    (["gate"], "llm_preflight.commands.gate._gate_main", "Cancelled."),
    (
        ["canary"],
        "llm_preflight.commands.canary._canary_main",
        "Cancelled. Requests already sent may be billed.",
    ),
    (
        ["draft-contract"],
        "llm_preflight.commands.draft_contract._draft_contract_main",
        ARTIFACTS,
    ),
    (
        ["retirement-pr"],
        "llm_preflight.commands.retirement_pr._retirement_pr_main",
        ARTIFACTS,
    ),
    (
        ["pricing-refresh"],
        "llm_preflight.commands.pricing_refresh._pricing_refresh_main",
        "Pricing refresh cancelled; no files changed.",
    ),
    (["watch-new"], "_watch_new_main", ARTIFACTS),
    (["approve-model"], "_approve_model_main", ARTIFACTS),
)


def _exit_code(argv, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *argv])
    try:
        cli.main()
    except SystemExit as exit_:
        return exit_.code
    except KeyboardInterrupt:
        pytest.fail(f"{argv} let Ctrl-C through as a traceback")
    return 0


@pytest.mark.parametrize(("argv", "function", "message"), INTERRUPTS)
def test_every_command_exits_130_on_interrupt(
    argv, function, message, monkeypatch, capsys
):
    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    module, _, name = function.rpartition(".")
    if module:
        owner = importlib.import_module(module)
    else:
        owner = catalog_commands if name in CATALOG else cli
    monkeypatch.setattr(owner, name, interrupt)

    assert _exit_code(argv, monkeypatch) == 130
    assert capsys.readouterr().err.splitlines()[-1] == message


# `{bad}` is the unreadable file; `ok.json` is a valid mock config.
READERS = (
    "{bad}",
    "ok.json --dry-run --baseline {bad}",
    "ok.json --dry-run --models-data {bad}",
    "ok.json --dry-run --changed-since {bad}",
    "--diff {bad} {bad}",
    "--replay {bad}",
    "catalog refresh {bad}",
    "catalog prepare {bad} --against {bad} --output out.json",
    "catalog probe {bad}",
    "catalog test {bad} --approved {bad} --output out.json",
    "models approve mock:local --from {bad}",
    "models remove mock:local --approved {bad}",
    "migrate {bad}",
    "report {bad}",
    "attest {bad}",
    "verify {bad}",
    "gate {bad} --records {bad} --repository owner/name",
    "canary compare {bad} {bad}",
    "draft-contract . --target {bad}",
    "retirement-pr --config {bad} --body body.md --allow-dirty",
    "pricing-refresh {bad}",
    "watch-new {bad}",
    "approve-model mock:local --from {bad}",
)


@pytest.mark.parametrize("text", ["{", "[" * 100_000], ids=["invalid", "nested"])
@pytest.mark.parametrize("command", READERS)
def test_every_command_reports_bad_json_without_traceback(
    command, text, tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    Path("bad.json").write_text(text)
    # `retirement-pr` reads its config only when the source has a retired model.
    Path("app.py").write_text('model = "claude-3-opus-20240229"\n')
    model = {"provider": "mock", "model": "local", "response": "ok"}
    Path("ok.json").write_text(json.dumps({"prompt": "ok", "models": [model]}))

    code = _exit_code(command.format(bad="bad.json").split(), monkeypatch)

    # `gate` answers "cannot decide" for a config it cannot read.
    assert code == (3 if command.startswith("gate") else 2)
    output = capsys.readouterr()
    assert "Traceback" not in output.out + output.err


def test_commands_package_is_shipped():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    include = re.search(r"packages\.find\]\ninclude = \[(.*)\]", pyproject)[1]

    assert (ROOT / "llm_preflight/commands/__init__.py").is_file()
    assert any(
        fnmatch("llm_preflight.commands", pattern)
        for pattern in re.findall(r'"([^"]+)"', include)
    )


def test_commands_do_not_import_cli():
    modules = list((ROOT / "llm_preflight/commands").glob("*.py"))
    assert modules
    for path in modules:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(alias.name for alias in node.names)]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            assert not {"cli", "llm_preflight.cli"} & set(names), path.name
