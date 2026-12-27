"""Print what the command line and the MCP server add to bare Python's start-up.

Usage: ``speed_budget.py [--runs N]``.

Each probe is a fresh interpreter running this checkout. The figures are medians
of wall-clock time, minus the median of an interpreter that does nothing. A
figure over its probe's limit fails the run, as does a probe that does not work.
The source scan reads the same generated files every time.
"""

from __future__ import annotations

import argparse
import json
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


def run_probe(probe: Probe) -> float:
    """Seconds one run of the probe takes, from process start to exit."""
    started = time.perf_counter()
    done = subprocess.run(  # nosec B603
        [sys.executable, *probe.args],
        input=probe.stdin,
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=60,
        check=False,  # reported below, with the probe's name
    )
    seconds = time.perf_counter() - started
    if done.returncode or probe.expects not in done.stdout:
        raise RuntimeError(
            f"{probe.name} did not work (exit {done.returncode}): {done.stderr[-500:]}"
        )
    return seconds


def measure(
    probes: tuple[Probe, ...] | list[Probe],
    runs: int,
    run: Callable[[Probe], float] = run_probe,
) -> tuple[float, dict[str, float]]:
    """Bare Python's median in ms, and what each probe's median adds to it.

    Probes take turns, so a busy spell on the machine touches all of them. The
    first round only warms the bytecode and file caches.
    """
    everything = (BARE, *probes)
    rounds = [[run(probe) for probe in everything] for _ in range(runs + 1)][1:]
    bare, *others = (
        statistics.median(column) * 1000 for column in zip(*rounds, strict=False)
    )
    return bare, {
        probe.name: value - bare for probe, value in zip(probes, others, strict=False)
    }


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise ValueError(text)
    return value


def main(
    argv: list[str] | None = None, run: Callable[[Probe], float] = run_probe
) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--runs", type=_positive, default=10, help="timed runs of each command"
    )
    runs = parser.parse_args(argv).runs
    with tempfile.TemporaryDirectory() as folder:
        write_scan_files(Path(folder))
        probes = (*PROBES, scan_probe(Path(folder)))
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
