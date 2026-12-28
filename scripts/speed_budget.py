"""Print what the command line and the MCP server add to bare Python's start-up.

Usage: ``speed_budget.py [--runs N] [--against DIR]``.

Each probe is a fresh interpreter running this checkout. The figures are medians
of wall-clock time, minus the median of an interpreter that does nothing. A
figure over its probe's limit fails the run, as does a probe that does not work.
The source scans read the same generated files every time.

With ``--against DIR``, DIR holding another version of the package, only the
templated YAML scan is timed: both trees take turns, and this checkout fails if
its scan, less its own audit of an empty folder, is the slower one. Both must
find the same number of model references.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import subprocess  # nosec B404
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent


class Probe(NamedTuple):
    name: str
    args: tuple[str, ...]
    stdin: str = ""
    expects: str = ""  # text a working command prints
    limit: float | None = None  # most ms it may add to bare Python
    cwd: Path = ROOT  # the folder whose package it runs


def _messages(*messages: dict[str, object]) -> str:
    return "".join(json.dumps({"jsonrpc": "2.0", **item}) + "\n" for item in messages)


MCP_SESSION = _messages(
    {
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "speed-budget", "version": "1"},
        },
    },
    {"method": "notifications/initialized"},
    {"id": 2, "method": "tools/list"},
)
BARE = Probe("bare Python", ("-c", "pass"))
PROBES = (
    Probe("--version", ("-m", "llm_preflight", "--version"), expects=".", limit=40),
    Probe("--help", ("-m", "llm_preflight", "--help"), expects="usage:", limit=40),
    Probe(
        "MCP start and tool list",
        ("-m", "llm_preflight.mcp", "--workspace", "."),
        stdin=MCP_SESSION,
        expects='"tools":[',
        limit=60,
    ),
)


_SCAN_FILES = {
    ".py": "import anthropic\n"
    + 'def ask(client):\n    return client.messages.create(model="claude-sonnet-4-5")\n'
    * 100,
    ".json": json.dumps([{"model": "gpt-4o", "temperature": 0}] * 200, indent=1),
    ".toml": '[[agents]]\nmodel = "gpt-4o"\n' * 200,
    ".ts": 'export const config = { model: "gpt-4o", temperature: 0 };\n' * 200,
    ".yaml": "- model: gpt-4o\n  temperature: 0\n" * 200,
}


def write_scan_files(folder: Path) -> None:
    """The fixed file set of the scan figure: ten of each format."""
    for suffix, text in _SCAN_FILES.items():
        for index in range(10):
            (folder / f"file{index}{suffix}").write_text(text, encoding="utf-8")


def scan_probe(folder: Path) -> Probe:
    """The audit of `folder`."""
    args = ("-m", "llm_preflight", "--audit-source", str(folder))
    # 30% over the slowest figure seen on main on GitHub's runner, 582.7 ms.
    return Probe("source scan of the fixed files", args, expects="50 files", limit=757)


# Each file is one way of templating YAML, with model keys that any version reads.
_TEMPLATED_FILES = {
    "helm": "{{- if .Values.enabled }}\n"
    "metadata:\n"
    '  name: {{ include "chart.fullname" . }}\n'
    "  labels:\n"
    '    {{- include "chart.labels" . | nindent 4 }}\n'
    "data:\n"
    "  model: gpt-4o\n"
    "  replicas: {{ .Values.replicas }}\n"
    "{{- end }}\n",
    "values": "- model: gpt-4o\n"
    "  host: {{ .Values.host }}\n"
    '  port: "{{ .Values.port }}"\n'
    "  url: https://{{ .Values.host }}/v1\n"
    "  timeout: {{ .Values.timeout | default 30 }}\n",
    "keys": "{{ .Values.name }}:\n  model: gpt-4o\n  temperature: 0\n",
    "two-line-keys": "{{ .Values.name\n}}:\n  model: gpt-4o\n  temperature: 0\n",
    "commented-values": "- model: gpt-4o\n"
    "  host: {{ .Values.host }} # why\n"
    '  port: "{{ .Values.port }}" # why\n',
    "quoted-keys": '"{{ .Values.name }}":\n  model: gpt-4o\n  temperature: 0\n',
    "prefixed-keys": "llm-{{ .Values.name }}:\n  model: gpt-4o\n  temperature: 0\n",
}
_TEMPLATED_BLOCKS = 60  # in each file, ten files of each kind
TEMPLATED_FOUND = len(_TEMPLATED_FILES) * 10 * _TEMPLATED_BLOCKS


def write_templated_files(folder: Path) -> None:
    """The fixed file set of the templated YAML figure."""
    for kind, block in _TEMPLATED_FILES.items():
        for index in range(10):
            path = folder / f"{kind}{index}.yaml"
            path.write_text(block * _TEMPLATED_BLOCKS, encoding="utf-8")


def templated_probe(folder: Path, tree: Path = ROOT) -> Probe:
    """The audit of the templated files in `folder` by the package in `tree`."""
    args = ("-m", "llm_preflight", "--audit-source", str(folder))
    name = "scan of templated YAML"
    # 30% over 336.7 ms, the slowest on GitHub's runner for the first four kinds.
    # The seven kinds have fewer blocks each, so that they take about as long.
    return Probe(name, args, expects="Coverage: ", limit=437, cwd=tree)


def empty_probe(folder: Path, tree: Path = ROOT) -> Probe:
    """The audit of an empty folder: what a scan costs before it reads a file."""
    args = ("-m", "llm_preflight", "--audit-source", str(folder))
    name = "audit of an empty folder"
    return Probe(name, args, expects="nothing was audited", cwd=tree)


def _finished(probe: Probe) -> subprocess.CompletedProcess[str]:
    """One run of the probe, which must have worked."""
    done = subprocess.run(  # nosec B603
        [sys.executable, *probe.args],
        input=probe.stdin,
        capture_output=True,
        text=True,
        cwd=probe.cwd,
        timeout=60,
        check=False,  # reported below, with the probe's name
    )
    if done.returncode or probe.expects not in done.stdout:
        raise RuntimeError(
            f"{probe.name} did not work (exit {done.returncode}): {done.stderr[-500:]}"
        )
    return done


def run_probe(probe: Probe) -> float:
    """Seconds one run of the probe takes, from process start to exit."""
    started = time.perf_counter()
    _finished(probe)
    return time.perf_counter() - started


def found_count(probe: Probe) -> str:
    """How many model references the probe's audit says it found."""
    output = _finished(probe).stdout
    line = re.search(r"^Coverage: \d+ model references? found", output, re.MULTILINE)
    if not line:
        raise RuntimeError(f"{probe.name} printed no coverage count")
    return line[0]


def measure(
    probes: tuple[Probe, ...] | list[Probe],
    runs: int,
    run: Callable[[Probe], float] = run_probe,
) -> tuple[float, dict[str, float]]:
    """Bare Python's median in ms, and what each probe's median adds to it.

    Probes take turns, so a busy spell on the machine touches all of them. The
    first round only warms the bytecode and file caches.
    """
    bare, *others = _medians((BARE, *probes), runs, run)
    return bare, {
        probe.name: value - bare for probe, value in zip(probes, others, strict=False)
    }


def _medians(
    probes: tuple[Probe, ...], runs: int, run: Callable[[Probe], float]
) -> list[float]:
    """Each probe's median in ms, after a round that only warms the caches."""
    rounds = [[run(probe) for probe in probes] for _ in range(runs + 1)][1:]
    return [statistics.median(column) * 1000 for column in zip(*rounds, strict=False)]


def compare(
    other: Path,
    runs: int,
    run: Callable[[Probe], float] = run_probe,
    count: Callable[[Probe], str] = found_count,
) -> int:
    """1 when this checkout scans templated YAML slower than the tree in `other`."""
    with (
        tempfile.TemporaryDirectory() as files,
        tempfile.TemporaryDirectory() as empty,
    ):
        write_templated_files(Path(files))
        trees = (ROOT, other)
        scans = [templated_probe(Path(files), tree) for tree in trees]
        ours, theirs = (count(probe) for probe in scans)
        if ours != theirs:
            print(
                f"not comparable: this checkout says {ours!r}, {other} says {theirs!r}",
                file=sys.stderr,
            )
            return 1
        probes = (*scans, *(empty_probe(Path(empty), tree) for tree in trees))
        here, there, here_empty, there_empty = _medians(probes, runs, run)
    # Judged as printed, to 0.1 ms.
    here, there = round(here - here_empty, 1), round(there - there_empty, 1)
    print(f"Scan of templated YAML less an empty audit, median of {runs}")
    print(f"this checkout: {here:.1f} ms")
    print(f"{other}: {there:.1f} ms")
    if here > there:
        print(f"this checkout is slower than {other}", file=sys.stderr)
        return 1
    return 0


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise ValueError(text)
    return value


def main(
    argv: list[str] | None = None,
    run: Callable[[Probe], float] = run_probe,
    count: Callable[[Probe], str] = found_count,
) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--runs", type=_positive, default=10, help="timed runs of each command"
    )
    parser.add_argument(
        "--against", type=Path, metavar="DIR", help="another version of the package"
    )
    options = parser.parse_args(argv)
    runs = options.runs
    if options.against:
        other = options.against.resolve()
        # Without it, Python would time an installed package instead.
        if not (other / "llm_preflight" / "__init__.py").is_file():
            parser.error(f"no llm_preflight package in {other}")
        return compare(other, runs, run, count)
    with (
        tempfile.TemporaryDirectory() as folder,
        tempfile.TemporaryDirectory() as templated,
    ):
        write_scan_files(Path(folder))
        write_templated_files(Path(templated))
        probes = (*PROBES, scan_probe(Path(folder)), templated_probe(Path(templated)))
        bare, over = measure(probes, runs, run)
    print(f"Speed, median of {runs}")
    print(f"bare Python: {bare:.1f} ms")
    failed = 0
    for probe in probes:
        milliseconds = over[probe.name]
        print(f"{probe.name}: {milliseconds:.1f} ms over bare Python")
        # Judged as printed, to 0.1 ms.
        if probe.limit is not None and round(milliseconds, 1) > probe.limit:
            print(
                f"over its limit: {probe.name} may add {probe.limit:g} ms",
                file=sys.stderr,
            )
            failed = 1
    return failed


if __name__ == "__main__":
    raise SystemExit(main())
