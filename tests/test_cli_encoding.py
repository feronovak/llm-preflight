"""A terminal whose encoding cannot print a character still gets the output."""

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from llm_preflight import canary, cli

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


def _escaped(text):
    """The text as an ASCII terminal gets it: JSON escapes for the rest."""
    return "".join(c if c.isascii() else json.dumps(c)[1:-1] for c in text)


_ODD = "é • \U0001f600"


def _draft_contract_args(tmp_path):
    (tmp_path / "app.py").write_text(
        "from typing import Literal\n"
        "from pydantic import BaseModel\n\n\n"
        "class Reply(BaseModel):\n"
        f'    status: Literal["{_ODD}", "ok"]\n',
        encoding="utf-8",
    )
    return ("draft-contract", ".", "--target", "app.py:Reply", "--json")


def _canary_compare_args(tmp_path):
    for name, observed in (("baseline", "old"), ("current", _ODD)):
        route = {"verdict": "passed", "observed_model": observed, "cases": {}}
        (tmp_path / f"{name}.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "kind": canary.FINGERPRINT_KIND,
                    "contract": {},
                    "routes": {"openai:m": route},
                }
            ),
            encoding="utf-8",
        )
    return ("canary", "compare", "baseline.json", "current.json", "--format", "json")


@pytest.mark.parametrize(
    "arguments",
    [_draft_contract_args, _canary_compare_args],
    ids=["draft-contract", "canary-compare"],
)
def test_ascii_terminal_json_equals_utf8_json(tmp_path, arguments):
    args = arguments(tmp_path)
    utf8 = _run(tmp_path, "utf-8", *args)
    ascii_ = _run(tmp_path, "ascii", *args)

    assert _ODD in utf8.stdout.decode("utf-8")
    assert ascii_.returncode == utf8.returncode
    assert json.loads(ascii_.stdout.decode("ascii")) == json.loads(utf8.stdout)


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
    expected = _escaped(utf8.stdout.decode("utf-8")).splitlines()
    printed = ascii_.stdout.decode("ascii").splitlines()
    assert len(printed) == len(expected)
    # A finished run prints its own timings, so only its last line is compared.
    if "--no-save" in args:
        assert printed[-1] == expected[-1]
    else:
        assert printed == expected


def test_streams_that_cannot_be_reconfigured_are_left_alone(monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(sys, "argv", ["llm-preflight", "--version"])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 0
    assert out.getvalue()
