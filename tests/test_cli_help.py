"""The help pages of every command, recorded so a refactor cannot change them.

To accept a deliberate change, run this file with `UPDATE_HELP_PAGES=1`.
"""

import os
import re
import sys
from pathlib import Path

import pytest

from llm_preflight.__main__ import main

PAGES = Path(__file__).parent / "fixtures" / "help"
COMMANDS = (
    "",
    "init",
    "catalog",
    "catalog init",
    "catalog refresh",
    "catalog prepare",
    "catalog probe",
    "catalog test",
    "models",
    "models approve",
    "models remove",
    "migrate",
    "report",
    "attest",
    "verify",
    "gate",
    "canary",
    "canary approve",
    "canary run",
    "canary accept",
    "canary compare",
    "draft-contract",
    "retirement-pr",
    "pricing-refresh",
)


@pytest.mark.parametrize("command", COMMANDS)
def test_help_text_is_unchanged(command, monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "100")
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *command.split(), "--help"])

    try:
        main()
    except SystemExit as exit_:
        assert exit_.code == 0

    page = PAGES / f"{command.replace(' ', '_') or 'main'}.txt"
    # Python versions wrap a long usage line differently, so only its words count.
    usage, blank, rest = capsys.readouterr().out.partition("\n\n")
    text = " ".join(usage.split()) + blank + re.sub(r"[ \t]+", " ", rest)
    if os.environ.get("UPDATE_HELP_PAGES"):
        page.write_text(text, encoding="utf-8")
    assert text == page.read_text(encoding="utf-8")
