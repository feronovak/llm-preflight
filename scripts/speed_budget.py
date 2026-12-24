"""Print what the command line and the MCP server add to bare Python's start-up.

Usage: ``speed_budget.py [--runs N]``.

Each probe is a fresh interpreter running this checkout. The figures are medians
of wall-clock time, minus the median of an interpreter that does nothing. No
figure fails the run; a probe that does not work does.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess  # nosec B404
import sys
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
    Probe("--version", ("-m", "llm_preflight", "--version"), expects="."),
    Probe("--help", ("-m", "llm_preflight", "--help"), expects="usage:"),
    Probe(
        "MCP start and tool list",
        ("-m", "llm_preflight.mcp", "--workspace", "."),
        stdin=MCP_SESSION,
        expects='"tools":[',
    ),
)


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
    bare, *others = (statistics.median(column) * 1000 for column in zip(*rounds))
    return bare, {probe.name: value - bare for probe, value in zip(probes, others)}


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
    bare, over = measure(PROBES, runs, run)
    print(f"Start-up speed, median of {runs} (printed only, no limit fails yet)")
    print(f"bare Python: {bare:.1f} ms")
    for name, milliseconds in over.items():
        print(f"{name}: {milliseconds:.1f} ms over bare Python")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
