"""Claude Code ``Stop`` hook: llm-preflight's no-spend checks after a turn.

It runs the installed CLI's ``--change-plan`` and, when the config declares
fixtures or tools, ``--contract-check``. It sends no provider request, writes no
approval and always exits 0: the only way it can block is the JSON ``decision``
field, after a contract check that ran and failed. Standard library only; the
``python3`` that runs it may not have the package installed.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess  # nosec B404
import sys
import tempfile
from pathlib import Path
from typing import Any

TIMEOUT_SECONDS: float = 25
DEFAULT_CONFIG = "benchmark.json"
STATE_FILE = "stop-hook-state.json"
MAX_SESSIONS = 100
MAX_RESULTS_PER_SESSION = 100
MAX_ITEMS = 10
MAX_TEXT = 300
NO_SPEND = "No paid request was made; a paid preflight needs your explicit instruction."
BLOCK_GUIDANCE = (
    "Treat this as evidence; do not weaken validators or fixtures; fix the "
    "integration or report the failure. Start no paid run."
)


class Inconclusive(Exception):
    """A check that could not run or could not be read. Never a pass."""


class Findings:
    """What the two checks reported about this turn's changes."""

    def __init__(self) -> None:
        self.triggers: list[dict[str, Any]] = []
        self.line_hashes: list[str] = []
        self.unreadable: list[str] = []
        self.fixtures: list[dict[str, Any]] = []
        self.failures: list[str] = []
        self.problems: list[str] = []
        self.commands: list[str] = []

    def digest(self) -> str:
        """Identify a result, so one session hears about it once."""
        content = [self.triggers, self.unreadable, self.fixtures, self.problems]
        if self.line_hashes:
            content.append(self.line_hashes)
        encoded = json.dumps(content, sort_keys=True).encode("ascii")
        return hashlib.sha256(encoded).hexdigest()


def _clean(value: Any) -> str:
    """Repository text as one bounded, printable line."""
    text = "".join(char if char.isprintable() else "?" for char in str(value))
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "..."


def _listed(items: list[str]) -> str:
    shown = list(dict.fromkeys(items))
    extra = len(shown) - MAX_ITEMS
    more = f"; and {extra} more" if extra > 0 else ""
    return "; ".join(shown[:MAX_ITEMS]) + more


def _records(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _run_cli(
    project: Path, config: str, check: str, exit_codes: tuple[int, ...]
) -> dict[str, Any]:
    executable = shutil.which("llm-preflight")
    if executable is None:
        raise Inconclusive("llm-preflight is not on PATH")
    name = check.split("=")[0]
    try:
        completed = subprocess.run(  # nosec B603
            [executable, config, check, "--json", "--no-env-file"],
            cwd=project,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise Inconclusive(f"{name} timed out after {TIMEOUT_SECONDS}s") from error
    except OSError as error:
        raise Inconclusive(f"{name} could not start") from error
    if completed.returncode not in exit_codes:
        raise Inconclusive(
            f"{name} exited {completed.returncode}; run it yourself to see why"
        )
    try:
        report = json.loads(completed.stdout)
    except ValueError:
        report = None
    if not isinstance(report, dict):
        raise Inconclusive(f"{name} gave no JSON report")
    return report


def _read_change_plan(project: Path, config: str, findings: Findings) -> None:
    report = _run_cli(project, config, "--change-plan=HEAD", (0,))
    plan = report.get("change_plan")
    commands = report.get("recommended_commands")
    if not isinstance(plan, dict) or not isinstance(commands, list):
        raise Inconclusive("--change-plan gave an unknown report")
    findings.triggers = _records(plan.get("triggers"))
    findings.line_hashes = _line_hashes(project, findings.triggers)
    findings.commands = [_clean(command) for command in commands]
    if plan.get("plan_incomplete"):
        unreadable = plan.get("unreadable_files")
        findings.unreadable = [str(path) for path in unreadable or []]
        findings.problems.append(
            "the change plan is incomplete; unreadable: "
            + _listed([_clean(path) for path in findings.unreadable])
        )


def _repository_root(project: Path) -> Path:
    """The directory the change plan's paths are relative to."""
    start = project.resolve()
    parents = (start, *start.parents)
    return next((path for path in parents if (path / ".git").exists()), start)


def _source_lines(path: Path) -> list[str]:
    """The file's lines; none when it cannot be read."""
    try:
        if not path.is_file():
            return []
        text = path.read_text(encoding="utf-8", errors="surrogateescape")
    except (OSError, ValueError):
        return []
    return text.splitlines()


def _line_hashes(project: Path, triggers: list[dict[str, Any]]) -> list[str]:
    """Tell unknown models apart by their line, which is never kept or printed.

    A deleted or staged-only copy is not in the work tree, so it has no hash.
    """
    root = _repository_root(project)
    files: dict[str, list[str]] = {}
    hashes = []
    for trigger in triggers:
        if trigger.get("kind") != "model_id" or trigger.get("model") is not None:
            continue
        number = trigger.get("line")
        if trigger.get("change") or not isinstance(number, int):
            continue
        name = str(trigger.get("path"))
        if name not in files:
            files[name] = _source_lines(root / name)
        if 0 < number <= len(files[name]):
            encoded = files[name][number - 1].encode("utf-8", "surrogateescape")
            hashes.append(hashlib.sha256(encoded).hexdigest())
    return hashes


def _fixture_results(report: dict[str, Any]) -> list[dict[str, Any]]:
    results = [{**item, "prompt": None} for item in _records(report.get("fixtures"))]
    for entry in _records(report.get("prompt_fixtures")):
        results.extend(
            {**item, "prompt": entry.get("prompt")}
            for item in _records(entry.get("fixtures"))
        )
    return results


def _failure_line(fixture: dict[str, Any]) -> str:
    prompt = fixture.get("prompt")
    owner = f"prompt {_clean(prompt)} " if prompt is not None else ""
    return (
        f"{owner}fixture {_clean(fixture.get('name'))} expected "
        f"{_clean(fixture.get('expected'))}, got {_clean(fixture.get('actual'))}"
    )


def _read_contract_check(project: Path, config: str, findings: Findings) -> None:
    report = _run_cli(project, config, "--contract-check", (0, 1))
    if not isinstance(report.get("ok"), bool):
        raise Inconclusive("--contract-check gave an unknown report")
    findings.fixtures = _fixture_results(report)
    if not report["ok"]:
        findings.failures = [
            _failure_line(item)
            for item in findings.fixtures
            if item.get("actual") != item.get("expected")
        ] or ["the report names no failing fixture"]


def inspect(project: Path, config: str) -> Findings | None:
    """Run the checks; None when the change touches no LLM surface."""
    findings = Findings()
    try:
        _read_change_plan(project, config, findings)
        if not findings.triggers and not findings.problems:
            return None
        if any("--contract-check" in command for command in findings.commands):
            _read_contract_check(project, config, findings)
    except Inconclusive as error:
        findings.problems.append(str(error))
    return findings


def _signal(trigger: dict[str, Any]) -> str:
    place = f"{_clean(trigger.get('path'))}:{_clean(trigger.get('line'))}"
    if trigger.get("kind") == "runtime_built":
        return f"a model built at run time at {place}"
    if trigger.get("kind") == "skipped":
        return f"a model value the scan skipped at {place}"
    if trigger.get("kind") == "model_id":
        if trigger.get("model") is None:
            return f"an unknown model ID at {place}"
        what = f"model ID {_clean(trigger.get('model'))}"
    else:
        what = _clean(trigger.get("field"))
    return f"{what} in {_clean(trigger.get('path'))}"


def _problem_lines(findings: Findings) -> list[str]:
    return [f"llm-preflight hook: inconclusive: {item}" for item in findings.problems]


def _warning(findings: Findings) -> str:
    lines = _problem_lines(findings)
    if findings.failures:
        lines.append(f"Contract check failed: {_listed(findings.failures)}.")
    if findings.triggers:
        signals = _listed([_signal(item) for item in findings.triggers])
        lines.append(f"llm-preflight: this change touches {signals}.")
    if findings.commands:
        lines.append("No-spend checks to run:")
        lines.extend(f"  {command}" for command in findings.commands)
    lines.append(NO_SPEND)
    return "\n".join(lines)


def _block_reason(findings: Findings) -> str:
    return "\n".join(
        [
            f"llm-preflight contract check failed: {_listed(findings.failures)}.",
            *_problem_lines(findings),
            BLOCK_GUIDANCE,
            NO_SPEND,
        ]
    )


def _load_sessions(path: Path) -> dict[str, Any]:
    try:
        sessions = json.loads(path.read_text(encoding="utf-8"))["sessions"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return sessions if isinstance(sessions, dict) else {}


def _save_sessions(path: Path, sessions: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # mkstemp creates the file with mode 0600.
    handle, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        json.dump({"sessions": sessions}, stream)
    os.replace(temporary, path)


def already_reported(session: Any, digest: str) -> bool:
    """Whether this session saw the result; remember it when it did not."""
    data = os.environ.get("CLAUDE_PLUGIN_DATA")
    if not data or not isinstance(session, str) or not session:
        return False
    path = Path(data) / STATE_FILE
    sessions = _load_sessions(path)
    previous = sessions.pop(session, None)
    seen = previous if isinstance(previous, list) else []
    if digest in seen:
        return True
    sessions[session] = [*seen, digest][-MAX_RESULTS_PER_SESSION:]
    recent = dict(list(sessions.items())[-MAX_SESSIONS:])
    # Without state the result is simply reported again.
    with contextlib.suppress(OSError):
        _save_sessions(path, recent)
    return False


def _read_input() -> dict[str, Any]:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def respond(payload: dict[str, Any]) -> dict[str, str] | None:
    """The hook's JSON output for one ``Stop`` event, or None to stay silent."""
    directory = os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd")
    if not isinstance(directory, str) or not directory:
        return None
    project = Path(directory)
    config = os.environ.get("CLAUDE_PLUGIN_OPTION_CONFIG") or DEFAULT_CONFIG
    if not (project / config).is_file():
        return None
    if config.startswith("-"):
        config = os.path.join(".", config)
    findings = inspect(project, config)
    if findings is None:
        return None
    if already_reported(payload.get("session_id"), findings.digest()):
        return None
    if findings.failures and not payload.get("stop_hook_active"):
        return {"decision": "block", "reason": _block_reason(findings)}
    return {"systemMessage": _warning(findings)}


def main() -> None:
    try:
        output = respond(_read_input())
    except Exception as error:  # noqa: BLE001 - a broken hook warns, never blocks
        reason = f"unexpected {type(error).__name__}"
        output = {"systemMessage": f"llm-preflight hook: inconclusive: {reason}"}
    if output is not None:
        print(json.dumps(output))


if __name__ == "__main__":
    main()
