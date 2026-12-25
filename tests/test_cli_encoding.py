"""A terminal whose encoding cannot print a character still gets the output."""

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from llm_preflight import cli

_ROOT = Path(__file__).parents[1]


def _run(cwd, encoding, *args):
    environment = dict(os.environ, PYTHONIOENCODING=encoding, PYTHONPATH=str(_ROOT))
    return subprocess.run(
        [sys.executable, "-m", "llm_preflight.cli", *args],
        cwd=cwd,
        env=environment,
        capture_output=True,
        check=False,
    )


@pytest.fixture
def project(tmp_path):
    (tmp_path / "benchmark.json").write_text(
        json.dumps(
            {
                "prompt": "Reply with café",
                "validation": {"exact": "café"},
                "models": [{"provider": "mock", "model": "zoë", "response": "café"}],
            }
        ),
        encoding="utf-8",
    )
    source = tmp_path / "zoë"
    source.mkdir()
    (source / "app.py").write_text('model = "gpt-3.5-turbo-0613"\n', encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    "args",
    [
        ("benchmark.json", "--dry-run"),
        ("--audit-source", "zoë"),
        ("--audit-source", "zoë", "--ci"),
        ("benchmark.json", "--no-save"),
    ],
    ids=["dry-run", "audit", "audit-ci", "run-report"],
)
def test_ascii_terminal_gets_the_whole_output_and_the_same_exit_code(project, args):
    utf8 = _run(project, "utf-8", *args)
    ascii_ = _run(project, "ascii", *args)

    assert not utf8.stdout.isascii()
    assert ascii_.returncode == utf8.returncode
    assert b"Traceback" not in ascii_.stderr
    assert b"codec" not in ascii_.stderr
    expected = utf8.stdout.decode("utf-8")
    expected = expected.encode("ascii", "backslashreplace").decode().splitlines()
    printed = ascii_.stdout.decode("ascii").splitlines()
    assert len(printed) == len(expected)
    assert printed[-1] == expected[-1]


def test_streams_that_cannot_be_reconfigured_are_left_alone(monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--version"])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 0
    assert out.getvalue()
