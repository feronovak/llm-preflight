"""The lint debt in `pyproject.toml` may only shrink.

`ruff check` skips every `(file, code)` pair under `per-file-ignores`, so these
tests run it again without the debt and compare what it finds.
"""

import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# Findings per code behind the debt entries. Lower a number when you fix one.
BASELINE = {
    "B904": 1,
    "B905": 35,
    "C901": 20,
    "PERF203": 2,
    "PERF401": 11,
    "PLR0911": 24,
    "PLR0912": 26,
    "PLR0913": 32,
    "PLR0915": 15,
    "PLR0917": 28,
    "PLR2004": 44,
    "RUF021": 5,
    "SIM105": 1,
    "SIM300": 1,
}
PERMANENT = {"tests/**": ["PLR0913", "PLR0917", "PLR2004"]}
TABLE = "[tool.ruff.lint.per-file-ignores]\n"
ENTRY = re.compile(r'"([^"]+)" = (\[[^\]]*\])')


def _ignores() -> dict[str, list[str]]:
    # Read without `tomllib`, which Python 3.10 does not have.
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    table = text.partition(TABLE)[2].partition("\n[")[0]
    ignores = {}
    for row in table.splitlines():
        if row and not row.startswith("#"):
            entry = ENTRY.fullmatch(row)
            assert entry, f"write one file per line: {row}"
            ignores[entry[1]] = json.loads(entry[2])
    return ignores


@pytest.fixture(scope="module")
def findings() -> list[tuple[str, str]]:
    """`(file, code)` for every finding with only the permanent ignores left."""
    permanent = ", ".join(
        f'"{path}" = {json.dumps(codes)}' for path, codes in PERMANENT.items()
    )
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            ".",
            "--exclude=results",
            "--no-cache",
            "--output-format=json",
            f"--config=lint.per-file-ignores={{{permanent}}}",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode in (0, 1), completed.stderr
    return [
        (Path(found["filename"]).relative_to(ROOT).as_posix(), found["code"])
        for found in json.loads(completed.stdout)
    ]


def test_lint_debt_equals_the_baseline(findings):
    assert dict(Counter(code for _path, code in findings)) == BASELINE


def test_every_ignored_file_still_needs_it(findings):
    ignores = _ignores()

    assert {path: ignores.pop(path, None) for path in PERMANENT} == PERMANENT
    listed = {(path, code) for path, codes in ignores.items() for code in codes}
    assert sorted(listed - set(findings)) == []
