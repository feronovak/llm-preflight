"""Format contract drafts and suggest follow-up commands."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from . import redaction


def next_commands(
    report: dict[str, Any],
    path: str | Path,
    target: str | None,
    responses: str | Path | None = None,
) -> list[str]:
    if not report["ok"]:
        return []
    if report["written"]:
        return [
            f"llm-preflight {shlex.quote(str(report['written']))} --contract-check --no-save"
        ]
    command = f"llm-preflight draft-contract {shlex.quote(str(path))}"
    if target:
        command += f" --target {shlex.quote(target)}"
    if responses:
        command += f" --responses {shlex.quote(str(responses))}"
    return [f"{command} --output benchmark.json"]


def format_report(report: dict[str, Any]) -> str:
    target = report["target"]
    lines = [
        "draft-contract: review required; this is a draft, not a verified contract"
    ]
    if target:
        lines.append(
            f"Target: {target['name']} ({target['kind']}) at {target['file']}:{target['line']}, selected by {target['selected_by']}"
        )
    else:
        lines.append("No single target model was selected.")
        lines += [
            f"  candidate: {item['name']} ({item['shape']}) at {item['file']}:{item['line']}"
            for item in report["candidates"]
        ]
    consumer = report["consumer"]
    if consumer["value"]:
        lines.append(f"Consumer: {consumer['value']} ({consumer['source']})")
    lines += [
        f"Rule {item['status']}: {item['path']} ({item['source']})"
        + (f" - {item['note']}" if item["note"] else "")
        for item in report["rules"]
    ]
    lines += [
        f"Not inferred: {item['construct']} at {item['source']} - {item['reason']}"
        for item in report["not_inferred"]
    ]
    lines += [
        f"Fixture {item['expect']}: {item['name']} ({item['origin']})"
        for item in report["fixtures"]
    ]
    lines += [
        f"Conflict: {item['source']} {item['reason']}" for item in report["conflicts"]
    ]
    files = report["files"]
    lines.append(
        f"Files read: {files['read']} ({files['selection']}), skipped {len(files['skipped'])}"
        + (", read limit reached" if files["limit_reached"] else "")
    )
    lines += [f"To do: {item}" for item in report["todo"]]
    config_at = len(lines)
    if report["written"]:
        lines.append(f"Wrote {report['written']}")
    lines += [f"Next: {item}" for item in report["next_commands"]]
    # Names come from the project's files, so control characters are escaped;
    # the JSON block already escapes them.
    shown = [redaction.printable(line) for line in lines]
    if report["config"] is not None:
        shown.insert(
            config_at, json.dumps(report["config"], indent=2, ensure_ascii=False)
        )
    return "\n".join(shown) + "\n"
