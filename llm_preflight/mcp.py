"""Modern (2026-07-28) local stdio MCP server for LLM Preflight."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import __version__, constants, contract_draft, doctor, migrate, model_data
from . import compare as comparison
from . import plan as planning
from .attestation import (
    DEFAULT_MAX_AGE_DAYS,
    gate,
    load_record,
    verify_record,
)
from .catalog import resolve_models
from .cli import (
    _format_audit_source,
    _format_gate,
    _format_verify,
    _verify_exit_code,
)
from .env import load_env_file, resolve_config_env_file
from .features import apply_model_aliases, apply_provider_presets
from .redaction import redact_secrets
from .retirements import today_utc
from .runner import (
    canonical_test_selector,
    load_config,
    require_prompt_selection,
    run_benchmark,
    validate_config_validations,
    validate_prompt_type,
)
from .source_audit import audit_source, display_path

PROTOCOL_VERSION = "2026-07-28"
STANDARD_PROTOCOL_VERSION = "2025-06-18"
SAFE_WORKFLOW_URI = "llm-preflight://guides/safe-workflow"
_OVERLAY_TOOLS = frozenset(
    {
        "audit_source",
        "validate_config",
        "dry_run_plan",
        "migrate_plan",
        "run_preflight",
    }
)
_MAX_AGE_DAYS = 3650
_MIGRATE_FOLLOW_UP = (
    "To check the candidate, save `candidate_config.config` beside the source "
    "config, then call `validate_config` and `dry_run_plan` on it, get explicit "
    "user approval, and only then call `run_preflight` with `confirm_paid_run`. "
    "`next_steps` uses CLI wording and `output` is not an accepted argument."
)
SAFE_WORKFLOW = """# Safe LLM Preflight workflow

In a repository with no benchmark config, call `audit_source` first. It
reports the literal model IDs in workspace source files with retirement and
pricing verdicts, without a config, credentials, or provider requests. Report
its `decision`: `fail` means a referenced model is retired, `inconclusive`
means one is retiring, its snapshot row is stale, it is an alias without a
safe mapping to one snapshot row (`alias_unmapped`), a selected file could not be
read, a folder could not be listed, or no file was read, `pass`
means every referenced model the snapshot lists is active, and `none` means
no reference is in the retirement snapshot. Report
`retirement_snapshot.valid_until`, the last day before the oldest bundled row
turns stale. A list of more than 25 references or
findings is cut to its 25 most severe, most severe first (a shorter list keeps
the CLI order), with totals in `counts`; pass `all: true` for every one. It
covers only literal model IDs; a model chosen at run time needs
review. Report `coverage.unknown`, `runtime_built` and `skipped` with the
decision: those models got no verdict, so a `pass` says nothing about them.
An unknown model has `model: null`: read its `path` at `line` to see it.

Report `call_sites` with a result of `still_breaks` or `needs_review` too: an
SDK call that needs more than the new model ID. The check is advisory and reads
only Anthropic Messages calls in Python.

Verdicts can come from the workspace's models data file
(`.llm-preflight/models.json`), which replaces bundled rows and which anyone who
can write to the workspace can change, you included. When `models_data` is not
null, report it and pass `all: true` to `audit_source`, so no replaced row is cut
from the list. Report every model whose `bundled_status` is `retired` or
`retiring`, even when the decision is `pass`: the bundled snapshot says so and
the file replaced that. Report also every model with `data_source: "overlay"`
and no `bundled_status`: the bundle has no verdict to compare the file with.

Start a preflight with a benchmark config that reflects the application's
prompt and response contract. The other MCP tools use an existing
workspace-relative config; they do not create or approve one. To start a
config from the application's own Python models, call `draft_contract`: it
returns a draft for a person to review and writes no file. Use the CLI's
`--contract-check` to prove accepted and rejected response fixtures locally
before a live run.

1. Call `validate_config` after an LLM integration change. This validates any
   local image fixture path, MIME type, size, and content fingerprint without a
   provider call, and runs the same native request checks as `--doctor`. Report
   `checks` when `ok` is false.
2. Call `dry_run_plan` and report the request bound, estimated cost (which is
   intentionally unavailable for image inputs), pricing
   coverage, every non-eligible smoke reason, and the `retirements` decision:
   `fail` means a selected model is retired, `inconclusive` means one is
   retiring, its snapshot row is stale, or it is an `alias_unmapped`. `ok` does
   not reflect it. `ok: false` means the plan breaks a limit: report
   `budget_limits.violations` (a request or cost cap, or incomplete pricing
   under `require_current_pricing`); a live run refuses with the same message.
   Report `retirements.snapshot.valid_until` with it: after that day the
   selected models' snapshot rows are stale and the decision turns
   `inconclusive`; it is absent when no selected model has a non-retired row.
   Report `pricing_warnings` too, including `owner_price_ignored`: an owner
   price the bundled snapshot replaced, so the cost figure is not the owner's.
3. Stop for explicit user approval before any live provider request. Do not
   infer approval from a plan, tool call, or configuration file.
4. Only then call `run_preflight` with `confirm_paid_run: true`; retain the
   returned decision evidence or compare it with `diff_baseline`.

For a retired or retiring model, `migrate_plan` returns the provider-named
replacement as an inline candidate and writes nothing. To check the candidate,
save `candidate_config.config` beside the source config, then run
`validate_config`, `dry_run_plan`, explicit approval and `run_preflight` with
`confirm_paid_run`. `next_steps` uses CLI wording and `output` is not an
accepted argument.

Source audit, mock and dry-run tools never load credentials or contact
providers. A live run does not approve a model, increase a budget, or replace
production approval.
Use `llm-preflight report` on saved JSON for offline HTML or Markdown export;
CI setup and report export are CLI workflows, not MCP tools.

To check proof of preflight, call `verify` on a record CI attested and report
its integrity and freshness separately, or call `gate` with the config, the
downloaded records, the selection CI runs (`prompt`, `tests`,
`environment`, `migration_check`, `smoke`) and the `repository` (OWNER/NAME)
the workspace belongs to; without it or GITHUB_REPOSITORY, or when the two
disagree, the gate cannot decide. Both read only workspace files and never contact a provider. Report the gate's `decision`, `why` and each `next` step.
A gate `pass` is not approval: it shows that a fresh passing record matches
this contract, never that a model, a budget, a merge or paid work is
approved. Never attest a record; that stays a CI step.
"""
_SELECTION_ARGUMENTS = {"prompt", "tests", "environment", "migration_check", "smoke"}


class ProtocolError(ValueError):
    def __init__(self, code: int, message: str, data: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.data = data


def _path(value: str, workspace: Path) -> Path:
    candidate = Path(value)
    if candidate.is_absolute():
        raise ValueError("paths must be relative to the MCP workspace")
    resolved = (workspace / candidate).resolve()
    if workspace != resolved and workspace not in resolved.parents:
        raise ValueError("path must stay within the MCP workspace")
    return resolved


def _workspace_overlay(tool: str, workspace: Path) -> model_data.Overlay | None:
    """The workspace's overlay, for the tools that apply one.

    `verify` and `gate` judge a change, so a file inside it must not clear it.
    No tool takes a path argument: an agent cannot pick the data that judges it.
    """
    default = workspace / constants.DEFAULT_OVERLAY
    if tool not in _OVERLAY_TOOLS or not os.path.lexists(default):
        return None
    label = constants.DEFAULT_OVERLAY.as_posix()
    return model_data.load_overlay(_path(label, workspace), label)


def _env_path(
    arguments: dict[str, Any],
    config_path: Path,
    workspace: Path,
    config: dict[str, Any],
) -> Path:
    """Return a workspace-contained explicit or config-selected env file."""
    if "env_file" in arguments:
        return _path(arguments["env_file"], workspace)
    env_path, _source = resolve_config_env_file(config_path, config)
    if env_path is None:
        raise ValueError("MCP live runs require an env-file resolution")
    resolved_workspace = workspace.resolve()
    if env_path != resolved_workspace and resolved_workspace not in env_path.parents:
        raise ValueError("path must stay within the MCP workspace")
    return env_path


def _meta(params: dict[str, Any]) -> dict[str, Any]:
    metadata = params.get("_meta")
    if (
        not isinstance(metadata, dict)
        or metadata.get("io.modelcontextprotocol/protocolVersion") != PROTOCOL_VERSION
    ):
        raise ProtocolError(
            -32022,
            "unsupported protocol version",
            {"supported": [PROTOCOL_VERSION]},
        )
    return metadata


def _arguments(name: str, arguments: Any) -> dict[str, Any]:
    allowed = {
        "audit_source": {"path", "all", "to"},
        "validate_config": {"config"},
        "dry_run_plan": {"config"},
        "migrate_plan": {"config"},
        "draft_contract": {"path", "target", "responses"},
        "run_preflight": {"config", "env_file", "confirm_paid_run"},
        "diff_baseline": {"baseline", "current"},
        "verify": {"record", "max_age_days"},
        "gate": {
            "config",
            "records",
            "max_age_days",
            "repository",
            *_SELECTION_ARGUMENTS,
        },
    }
    required: dict[str, set[str]] = {
        "audit_source": set(),
        "validate_config": {"config"},
        "dry_run_plan": {"config"},
        "migrate_plan": {"config"},
        "draft_contract": {"path"},
        "run_preflight": {"config"},
        "diff_baseline": {"baseline", "current"},
        "verify": {"record"},
        "gate": {"records"},
    }
    if name not in allowed:
        raise ProtocolError(-32602, f"unknown tool: {name}")
    if not isinstance(arguments, dict):
        raise ProtocolError(-32602, "tool arguments must be an object")
    if set(arguments) - allowed[name] or required[name] - set(arguments):
        raise ProtocolError(-32602, "tool arguments do not match the declared schema")
    if any(
        not isinstance(arguments[key], str) or not arguments[key]
        for key in arguments
        if key
        in {
            "path",
            "target",
            "responses",
            "config",
            "env_file",
            "baseline",
            "current",
            "record",
            "prompt",
            "tests",
            "environment",
            "repository",
        }
    ):
        raise ProtocolError(-32602, "path arguments must be non-empty strings")
    if "to" in arguments and (
        not isinstance(arguments["to"], str) or not arguments["to"]
    ):
        raise ProtocolError(-32602, "to must be a non-empty model ID")
    if "records" in arguments and (
        not isinstance(arguments["records"], list)
        or not arguments["records"]
        or not all(isinstance(item, str) and item for item in arguments["records"])
    ):
        raise ProtocolError(-32602, "records must be a non-empty list of paths")
    if "max_age_days" in arguments and (
        not isinstance(arguments["max_age_days"], int)
        or isinstance(arguments["max_age_days"], bool)
        or not 1 <= arguments["max_age_days"] <= _MAX_AGE_DAYS
    ):
        raise ProtocolError(-32602, "max_age_days must be a whole number, 1 to 3650")
    for flag in ("migration_check", "smoke"):
        if flag in arguments and not isinstance(arguments[flag], bool):
            raise ProtocolError(-32602, f"{flag} must be a boolean")
    if "all" in arguments and not isinstance(arguments["all"], bool):
        raise ProtocolError(-32602, "all must be a boolean")
    if "confirm_paid_run" in arguments and not isinstance(
        arguments["confirm_paid_run"], bool
    ):
        raise ProtocolError(-32602, "confirm_paid_run must be a boolean")
    return arguments


@contextmanager
def _temporary_env(path: Path):
    before = dict(os.environ)
    try:
        load_env_file(path)
        yield
    finally:
        os.environ.clear()
        os.environ.update(before)


# A root is a path start, not the tail of a longer path or URL.
_ROOT_START = r"(?<![\w.\-/\\:])"


def _relative_text(text: str, workspace: Path) -> str:
    """Error text with the workspace prefix removed, so a path reads relative to
    the workspace root and the root itself reads `.`; a sibling directory that
    only shares the prefix stays untouched. `OSError` shows a file name with
    `repr()`, so each root is matched plain and `repr`-escaped."""
    plain = (str(workspace), display_path(workspace))
    roots = {*plain, *(repr(root)[1:-1] for root in plain)}
    for root in sorted(roots, key=len, reverse=True):
        escaped = re.escape(root)
        text = re.sub(_ROOT_START + escaped + r"(?:/|\\\\|\\)", "", text)
        text = re.sub(_ROOT_START + escaped + r"(?![\w.\-/\\])", ".", text)
    return text


def _config_json(path: Path) -> Any:
    name = display_path(path)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        raise ValueError(f"config {name}: not valid JSON: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"config {name}: not valid JSON: {exc.msg} "
            f"(line {exc.lineno} column {exc.colno})"
        ) from exc


def _prompt_file_error(path: Path, parsed: Any) -> ValueError | None:
    """Name the `prompt_file` whose text is not UTF-8, once the config itself
    has decoded."""
    for index, prompt in enumerate(parsed.get("prompts", [])):
        try:
            (path.parent / prompt["prompt_file"]).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return ValueError(f"prompts[{index}].prompt_file: not valid UTF-8 text")
        except (OSError, KeyError, TypeError):
            continue
    return None


def _config(path: Path) -> dict[str, Any]:
    parsed = _config_json(path)
    try:
        loaded = load_config(path)
    except UnicodeDecodeError as exc:
        raise _prompt_file_error(path, parsed) or exc from exc
    config = apply_provider_presets(apply_model_aliases(loaded))
    validate_config_validations(config)
    return config


def _readonly_config(path: Path) -> dict[str, Any]:
    config = _config(path)
    if config.get("discovery"):
        raise ValueError("read-only MCP tools do not resolve provider discovery")
    return config


def _gate_selection(arguments: dict[str, Any]) -> dict[str, Any]:
    """The gate's selection, refusing the combinations a run refuses."""
    if arguments.get("migration_check") and (
        "tests" in arguments or "prompt" in arguments
    ):
        raise ValueError("migration_check cannot be combined with tests or prompt")
    if "tests" in arguments and "prompt" in arguments:
        raise ValueError("tests cannot be combined with prompt")
    return {
        "prompt": arguments.get("prompt"),
        "tests": canonical_test_selector(arguments["tests"])
        if "tests" in arguments
        else None,
        "environment": arguments.get("environment"),
        "migrationCheck": arguments.get("migration_check", False),
        "smoke": arguments.get("smoke", False),
    }


def _redact_text_only(value: Any) -> Any:
    """Redact string values and names, never a name's value: a schema property
    called `password` is a name, not a credential. `main()` uses it as the final
    pass over every response."""
    if isinstance(value, dict):
        return {
            redact_secrets(key) if isinstance(key, str) else key: _redact_text_only(
                item
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_text_only(item) for item in value]
    return redact_secrets(value) if isinstance(value, str) else value


def _first_difference(before: Any, after: Any, path: str = "config") -> str | None:
    if isinstance(before, dict) and isinstance(after, dict):
        for (key, left), (other, right) in zip(before.items(), after.items()):
            found = f"{path}.{key}" if key != other else None
            found = found or _first_difference(left, right, f"{path}.{key}")
            if found:
                return found
        return None
    if isinstance(before, list) and isinstance(after, list):
        for index, (left, right) in enumerate(zip(before, after)):
            found = _first_difference(left, right, f"{path}[{index}]")
            if found:
                return found
        return None
    return None if before == after else path


_AUDIT_RESULT_LIMIT = 25
_AUDIT_SEVERITY = (
    "retired",
    "retiring",
    "stale",
    "alias_unmapped",
    "unknown",
    "active",
)


def _severity(item: dict[str, Any]) -> int:
    status = item["retirement"]["status"]
    order = _AUDIT_SEVERITY
    return order.index(status) if status in order else len(order)


def _most_severe(items: list[dict[str, Any]], everything: bool) -> list[dict[str, Any]]:
    """`items` as they are when they fit the limit; else the most severe ones."""
    if everything or len(items) <= _AUDIT_RESULT_LIMIT:
        return items
    return sorted(items, key=_severity)[:_AUDIT_RESULT_LIMIT]


def _worst_calls(sites: list[dict[str, Any]], everything: bool) -> list[dict[str, Any]]:
    """Call sites as they are when they fit the limit; else the worst ones."""
    if everything or len(sites) <= _AUDIT_RESULT_LIMIT:
        return sites
    worst = sorted(sites, key=lambda site: constants.RESULTS.index(site["result"]))
    return worst[:_AUDIT_RESULT_LIMIT]


def _bounded_audit(audit: dict[str, Any], *, everything: bool) -> dict[str, Any]:
    """The audit with its totals and, unless `everything`, the most severe
    references and findings up to the limit (file and line order within a status)."""
    references, findings = audit["references"], audit["findings"]
    by_status: dict[str, int] = {}
    for item in references:
        status = item["retirement"]["status"]
        by_status[status] = by_status.get(status, 0) + 1
    counts = {
        "references": len(references),
        "findings": len(findings),
        "by_status": by_status,
    }
    shown_references = _most_severe(references, everything)
    shown_findings = _most_severe(findings, everything)
    shown_calls = _worst_calls(audit["call_sites"], everything)
    unresolved = audit["unresolved"]
    shown_unresolved = unresolved if everything else unresolved[:_AUDIT_RESULT_LIMIT]
    return {
        **audit,
        "unresolved": shown_unresolved,
        "references": shown_references,
        "findings": shown_findings,
        "call_sites": shown_calls,
        "limit": None if everything else _AUDIT_RESULT_LIMIT,
        "omitted": {
            "references": len(references) - len(shown_references),
            "findings": len(findings) - len(shown_findings),
            "unresolved": len(unresolved) - len(shown_unresolved),
            "call_sites": len(audit["call_sites"]) - len(shown_calls),
        },
        "counts": counts,
    }


def _cap_migrate_calls(report: dict[str, Any]) -> None:
    """Keep the worst calls of a `migrate_plan` report, and say what was cut."""
    if report["call_sites"] is None:  # no source file was read
        return
    sites = sorted(
        report["call_sites"], key=lambda s: constants.RESULTS.index(s["result"])
    )
    report["call_sites"] = sites[:_AUDIT_RESULT_LIMIT]
    if cut := len(sites) - len(report["call_sites"]):
        report["warnings"].append(
            f"{cut} more calls are not listed; audit_source with all lists every one"
        )


def _tool_result(
    value: dict[str, Any],
    *,
    error: bool = False,
    standard: bool = False,
    summary: str | None = None,
    redact_keys: bool = True,
) -> dict[str, Any]:
    safe = redact_secrets(value) if redact_keys else value
    # A summary leads the text content; the serialized JSON stays for clients
    # that read text instead of structured content.
    content = [{"type": "text", "text": redact_secrets(summary)}] if summary else []
    content.append({"type": "text", "text": json.dumps(safe, sort_keys=True)})
    result: dict[str, Any] = {
        "content": content,
        "structuredContent": safe,
        "isError": error,
    }
    if not standard:
        result["resultType"] = "complete"
    return result


def _output_schema(
    success_properties: dict[str, Any], success_required: list[str], description: str
) -> dict[str, Any]:
    """Describe stable response fields while allowing benchmark extensions."""
    return {
        "type": "object",
        "oneOf": [
            {
                "type": "object",
                "properties": {"error": {"type": "string"}},
                "required": ["error"],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "description": description,
                "properties": success_properties,
                "required": success_required,
                "additionalProperties": True,
            },
        ],
    }


def _tools() -> list[dict[str, Any]]:
    path_schema = {"type": "string", "minLength": 1}
    optional_number_schema = {"type": ["number", "null"]}
    strings_schema = {"type": "array", "items": {"type": "string"}}
    retirement_schema = {
        "type": "object",
        "properties": {
            "status": {
                "enum": [
                    "active",
                    "retiring",
                    "retired",
                    "stale",
                    "alias_unmapped",
                    "unknown",
                ]
            },
            "decision": {"enum": ["pass", "inconclusive", "fail", "none"]},
            "reason": {"type": "string"},
            "next_step": {"type": "string"},
            "retirement_date": {"type": "string"},
            "replacement": {"type": "string"},
            "replacement_status": {
                "enum": ["active", "retiring", "retired", "unknown"]
            },
            "next_command": {"type": "string"},
            "matched_id": {"type": "string"},
            "alias_candidates": strings_schema,
            "as_of": {"type": "string"},
            "source_url": {"type": "string"},
            "data_source": {"enum": ["bundled", "overlay", None]},
            "data_age_days": {"type": ["integer", "null"]},
            "bundled_status": {"enum": ["active", "retiring", "retired"]},
            "replacement_chain": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "model": {"type": "string"},
                        "status": {
                            "enum": ["active", "retiring", "retired", "unknown"]
                        },
                    },
                    "required": ["model", "status"],
                },
            },
        },
        "required": ["status", "decision", "reason", "next_step"],
        "additionalProperties": True,
    }
    reference_schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "line": {"type": "integer", "minimum": 1},
            "provider": {"type": ["string", "null"]},
            "model": {
                "type": ["string", "null"],
                "description": "The ID as written when the bundled tables or the overlay hold it; null otherwise.",
            },
            "status": {"enum": ["pricing_known", "pricing_unknown"]},
            "confidence": {"enum": ["official_snapshot", "user_overlay", "unknown"]},
            "retirement": retirement_schema,
        },
        "required": [
            "path",
            "line",
            "provider",
            "model",
            "status",
            "confidence",
            "retirement",
        ],
        "additionalProperties": True,
    }
    count_schema = {"type": "integer", "minimum": 0}
    text_schema = {"type": "string"}
    call_finding = {
        "rule": text_schema,
        "effect": {"enum": ["breaks", "may_break"]},
        "field": text_schema,
        "message": text_schema,
        "fix": text_schema,
        "source_url": text_schema,
        "as_of": text_schema,
        "data_source": {"enum": ["bundled", "overlay"]},
    }
    call_site = {
        "path": text_schema,
        "line": {"type": "integer", "minimum": 1},
        "provider": text_schema,
        "model": {"type": ["string", "null"]},
        "target_model": {"type": ["string", "null"]},
        "target_reason": text_schema,
        "result": {"enum": list(constants.RESULTS)},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": call_finding,
                "required": list(call_finding),
                "additionalProperties": False,
            },
        },
        "not_checked": strings_schema,
    }
    call_summary = ("found", *constants.RESULTS, "files_not_parsed")
    error_or_audit = _output_schema(
        {
            "root": {"type": "string"},
            "network_accessed": {"const": False},
            "files_scanned": {"type": "integer", "minimum": 0},
            "file_selection": {"enum": ["git", "filesystem", "file"]},
            "file_selection_reason": {
                "type": ["string", "null"],
                "description": "Why Git did not select the files; null unless file_selection is filesystem.",
            },
            "files_unreadable": {"type": "integer", "minimum": 0},
            "references": {"type": "array", "items": reference_schema},
            "coverage": {
                "type": "object",
                "description": "What the scan found over the full audit.",
                "properties": {
                    key: {"type": "integer", "minimum": 0}
                    for key in ("found", "unknown", "runtime_built", "skipped")
                },
                "required": ["found", "unknown", "runtime_built", "skipped"],
                "additionalProperties": False,
            },
            "unresolved": {
                "type": "array",
                "description": "Models built at run time and values skipped at a model key.",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "line": {"type": "integer", "minimum": 1},
                        "kind": {"enum": ["runtime_built", "skipped"]},
                    },
                    "required": ["path", "line", "kind"],
                    "additionalProperties": False,
                },
            },
            "findings": {"type": "array", "items": reference_schema},
            "call_sites": {
                "type": "array",
                "description": "SDK calls checked against the model they move to; advisory.",
                "items": {
                    "type": "object",
                    "properties": call_site,
                    "required": list(call_site),
                    "additionalProperties": False,
                },
            },
            "call_summary": {
                "type": "object",
                "description": "Totals over every call; the four results add up to found.",
                "properties": {key: count_schema for key in call_summary},
                "required": list(call_summary),
                "additionalProperties": False,
            },
            "ok": {"const": True},
            "decision": {"enum": ["fail", "inconclusive", "pass", "none"]},
            "next_commands": strings_schema,
            "retirement_snapshot": {
                "type": "object",
                "properties": {
                    "providers": strings_schema,
                    "rows": {"type": "integer", "minimum": 0},
                    "oldest_as_of": {"type": "string"},
                    "newest_as_of": {"type": "string"},
                    "valid_until": {"type": "string"},
                },
                "required": ["providers", "rows", "oldest_as_of", "newest_as_of"],
                "additionalProperties": True,
            },
            "confidence": {"type": "string"},
            "notes": strings_schema,
            "models_data": {"type": ["string", "null"]},
            "limit": {
                "type": ["integer", "null"],
                "description": "Entries shown per list; null when all was requested.",
            },
            "omitted": {
                "type": "object",
                "properties": {
                    "references": {"type": "integer", "minimum": 0},
                    "findings": {"type": "integer", "minimum": 0},
                    "unresolved": {"type": "integer", "minimum": 0},
                    "call_sites": {"type": "integer", "minimum": 0},
                },
                "required": ["references", "findings", "unresolved", "call_sites"],
                "additionalProperties": False,
            },
            "counts": {
                "type": "object",
                "description": "Totals over the full audit.",
                "properties": {
                    "references": {"type": "integer", "minimum": 0},
                    "findings": {"type": "integer", "minimum": 0},
                    "by_status": {
                        "type": "object",
                        "additionalProperties": {"type": "integer", "minimum": 0},
                    },
                },
                "required": ["references", "findings", "by_status"],
                "additionalProperties": False,
            },
        },
        [
            "root",
            "network_accessed",
            "files_scanned",
            "file_selection",
            "file_selection_reason",
            "files_unreadable",
            "references",
            "coverage",
            "unresolved",
            "findings",
            "call_sites",
            "call_summary",
            "ok",
            "decision",
            "next_commands",
            "retirement_snapshot",
            "confidence",
            "notes",
            "limit",
            "omitted",
            "counts",
        ],
        "The CLI --audit-source --json object. decision is the worst retirement decision across references; none means no reference is in the retirement snapshot. The decision is inconclusive when a selected file could not be read or a folder could not be listed, unless a retired model makes it fail, and when no file was read. files_unreadable counts both. ok does not reflect it.",
    )
    error_or_validate = _output_schema(
        {
            "ok": {
                "type": "boolean",
                "description": "False when a native request check refuses a planned request, or the profile selection or request plan is invalid; see checks.",
            },
            "name": {
                "type": ["string", "null", "number", "boolean", "object", "array"],
                "description": "Configured label, preserved as accepted JSON metadata.",
            },
            "models": {"type": "integer", "minimum": 0},
            "checks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "ok": {"const": False},
                        "model": {"type": "string"},
                        "message": {"type": "string"},
                    },
                    "required": ["ok", "model", "message"],
                },
                "description": "One entry per model a native request check refuses, or whose profile selection or request plan is invalid, as --doctor reports it; empty when ok is true.",
            },
        },
        ["ok", "name", "models", "checks"],
        "Validated local configuration summary.",
    )
    error_or_draft = _output_schema(
        {
            "schema_version": {"type": "integer", "minimum": 1},
            "ok": {"type": "boolean"},
            "review_required": {"const": True},
            "target": {"type": ["object", "null"]},
            "candidates": {"type": "array", "items": {"type": "object"}},
            "consumer": {"type": "object"},
            "rules": {"type": "array", "items": {"type": "object"}},
            "not_inferred": {"type": "array", "items": {"type": "object"}},
            "fixtures": {"type": "array", "items": {"type": "object"}},
            "conflicts": {"type": "array", "items": {"type": "object"}},
            "files": {"type": "object"},
            "todo": {"type": "array", "items": {"type": "string"}},
            "config": {"type": ["object", "null"]},
            "written": {"type": "null"},
            "next_commands": {"type": "array", "items": {"type": "string"}},
        },
        [
            "schema_version",
            "ok",
            "review_required",
            "target",
            "candidates",
            "consumer",
            "rules",
            "not_inferred",
            "fixtures",
            "conflicts",
            "files",
            "todo",
            "config",
            "written",
            "next_commands",
        ],
        "The CLI draft-contract --json object. ok is false when no single model could be drafted; config is then null. review_required is always true: the draft is for a person to review.",
    )
    error_or_migrate = _output_schema(
        {
            "schema_version": {"type": "integer", "minimum": 1},
            "kind": {"const": "migrate"},
            "decision": {"enum": ["fail", "inconclusive", "pass", "none"]},
            "models": {"type": "array", "items": {"type": "object"}},
            "call_sites": {
                "type": ["array", "null"],
                "items": {"type": "object"},
                "description": "Anthropic Messages calls in Python in the workspace that use a replaced model, worst first, at most 25; advisory. Other SDKs and languages are not checked: warnings count the references left out.",
            },
            "call_sites_scan": {
                "type": ["object", "null"],
                "properties": {
                    "path": {"type": "string"},
                    "files_scanned": {"type": "integer", "minimum": 0},
                },
                "required": ["path", "files_scanned"],
                "additionalProperties": False,
            },
            "candidate_config": {"type": ["object", "null"]},
            "plan": {"type": "null"},
            "approval": {
                "type": "object",
                "properties": {"state": {"const": "missing"}},
                "required": ["state"],
            },
            "smoke": {"type": "null"},
            "paid_requests_made": {"const": 0},
            "warnings": {"type": "array", "items": {"type": "string"}},
            "next_steps": {"type": "array", "items": {"type": "string"}},
            "models_data": {"type": ["string", "null"]},
        },
        [
            "schema_version",
            "kind",
            "decision",
            "models",
            "call_sites",
            "call_sites_scan",
            "candidate_config",
            "plan",
            "approval",
            "smoke",
            "paid_requests_made",
            "warnings",
            "next_steps",
        ],
        "Retired-model migration report with an inline redacted candidate config.",
    )
    error_or_dry_run = _output_schema(
        {
            "ok": {"type": "boolean"},
            "models": {"type": "array", "items": {"type": "object"}},
            "requests": {"type": "integer", "minimum": 0},
            "possible_requests": {"type": "integer", "minimum": 0},
            "retry_max_attempts": {"type": "integer", "minimum": 1},
            "estimated_cost_usd": optional_number_schema,
            "maximum_estimated_cost_usd": optional_number_schema,
            "budget_limits": {
                "type": "object",
                "properties": {
                    "max_requests": {"type": ["integer", "number", "null"]},
                    "max_estimated_cost_usd": optional_number_schema,
                    "violations": strings_schema,
                },
                "required": ["max_requests", "max_estimated_cost_usd", "violations"],
            },
            "pricing_ledger": {"type": "array", "items": {"type": "object"}},
            "pricing_fingerprint": {"type": "string"},
            "pricing_warnings": {"type": "array", "items": {"type": "object"}},
            "pricing_coverage": {"type": "object"},
            "smoke_eligibility": {"type": "object"},
            "retirements": {"type": "object"},
            "models_data": {"type": ["string", "null"]},
            "benchmark": {"description": "Configured benchmark name."},
            "tests": {"type": "array", "items": {"type": "string"}},
            "test_breakdown": {"type": "array", "items": {"type": "object"}},
            "configuration_warnings": {"type": "array", "items": {"type": "object"}},
            "presets": {"type": "array", "items": {"type": "string"}},
            "request": {"type": "object"},
            "save_responses": {"description": "Configured response retention."},
            "stop_on": {"description": "Configured stop condition."},
        },
        [
            "ok",
            "models",
            "requests",
            "possible_requests",
            "retry_max_attempts",
            "estimated_cost_usd",
            "maximum_estimated_cost_usd",
            "budget_limits",
            "pricing_ledger",
            "pricing_fingerprint",
            "pricing_warnings",
            "pricing_coverage",
            "smoke_eligibility",
            "retirements",
            "benchmark",
            "tests",
            "test_breakdown",
            "configuration_warnings",
            "presets",
            "request",
            "save_responses",
            "stop_on",
        ],
        "The CLI --dry-run plan with the pricing ledger: resolved models, request bound, cost estimate, pricing evidence, and retirement verdicts.",
    )
    error_or_run = _output_schema(
        {
            "models": {"type": "array", "items": {"type": "object"}},
            "decision": {
                "type": "object",
                "properties": {
                    "schema_version": {"type": "integer"},
                    "state": {"enum": ["pass", "fail", "inconclusive"]},
                    "reason_code": {"type": "string"},
                    "reason": {"type": "string"},
                    "safe_next_command": {"type": "string"},
                    "blocking_warnings": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "required": [
                    "schema_version",
                    "state",
                    "reason_code",
                    "reason",
                    "safe_next_command",
                    "blocking_warnings",
                ],
                "additionalProperties": True,
            },
        },
        ["decision", "models"],
        "Completed local preflight evidence. A decision of inconclusive is not approval.",
    )
    error_or_diff = _output_schema(
        {
            "ok": {"type": "boolean"},
            "models": {"type": "array", "items": {"type": "object"}},
        },
        ["ok", "models"],
        "Comparison of two saved local result artifacts.",
    )
    nullable_string = {"type": ["string", "null"]}
    nullable_count = {"type": ["integer", "null"], "minimum": 0}
    max_age_schema = {"type": "integer", "minimum": 1, "maximum": _MAX_AGE_DAYS}
    record_results = ["PASSED", "WARNED", "FAILED", None]
    origins = ["github-actions", "local", None]
    route_schema = {
        "type": "object",
        "properties": {
            "provider": {"type": "string"},
            "model": {"type": "string"},
            "observed_model": {
                "type": ["string", "array", "null"],
                "items": {"type": "string"},
                "description": "The model the provider reported answering: one string, the distinct strings when responses disagreed, or null when none was reported.",
            },
        },
        "required": ["provider", "model", "observed_model"],
        "additionalProperties": True,
    }
    retired_route_schema = {
        "type": "object",
        "properties": {
            "provider": nullable_string,
            "model": {"type": "string"},
            "retirement_date": nullable_string,
        },
        "required": ["provider", "model", "retirement_date"],
        "additionalProperties": True,
    }
    selection_schema = {
        "type": "object",
        "properties": {
            "prompt": nullable_string,
            "tests": nullable_string,
            "environment": nullable_string,
            "migrationCheck": {"type": "boolean"},
            "smoke": {"type": "boolean"},
            "repetitions": {"type": ["integer", "null"], "minimum": 1},
        },
        "required": [
            "prompt",
            "tests",
            "environment",
            "migrationCheck",
            "smoke",
            "repetitions",
        ],
        "additionalProperties": False,
    }
    blocked_codes = [
        "foreign_record",
        "selection_changed",
        "contract_changed",
        "routes_changed",
        "prompt_changed",
        "stale",
        "superseded",
        "inconclusive_record",
        "failed_record",
        "inconsistent_record",
        "committed_record",
        "local_record",
    ]
    error_or_verify = _output_schema(
        {
            "record": {"type": "string"},
            "result": {"enum": record_results},
            "integrity": {
                "type": "object",
                "properties": {
                    "ok": {"type": "boolean"},
                    "problems": strings_schema,
                    "subjects": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "role": {"enum": ["config", "result"]},
                                "state": {"enum": ["matches", "differs", "absent"]},
                            },
                            "required": ["name", "role", "state"],
                            "additionalProperties": True,
                        },
                    },
                },
                "required": ["ok", "problems", "subjects"],
                "additionalProperties": True,
            },
            "routes": {"type": "array", "items": route_schema},
            "freshness": {
                "type": "object",
                "properties": {
                    "state": {"enum": ["fresh", "stale", "superseded", "unknown"]},
                    "checked_at": nullable_string,
                    "age_days": nullable_count,
                    "max_age_days": max_age_schema,
                    "valid_until": nullable_string,
                    "retired_routes": {"type": "array", "items": retired_route_schema},
                },
                "required": [
                    "state",
                    "checked_at",
                    "age_days",
                    "max_age_days",
                    "valid_until",
                    "retired_routes",
                ],
                "additionalProperties": True,
            },
            "retirement_snapshot": {"type": "string"},
            "origin": {"enum": origins},
            "repository": nullable_string,
            "server_url": nullable_string,
            "url": nullable_string,
            "signature": {"type": "string"},
        },
        [
            "record",
            "result",
            "integrity",
            "routes",
            "freshness",
            "retirement_snapshot",
            "origin",
            "repository",
            "server_url",
            "url",
            "signature",
        ],
        "The CLI verify --json report. Integrity and freshness are separate; neither is approval, and the signature is not checked here.",
    )
    error_or_gate = _output_schema(
        {
            "decision": {"enum": ["pass", "blocked", "undecided"]},
            "reason_code": {
                "enum": ["fresh_pass", "no_record", *blocked_codes]
                + ["config_error", "record_error", "repository_unknown"]
            },
            "why": {"type": "string"},
            "next": strings_schema,
            "records": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "verdict": {"enum": ["pass", *blocked_codes, "record_error"]},
                        "reason": {"type": "string"},
                        "result": {"enum": record_results},
                        "origin": {"enum": origins},
                        "run_id": nullable_string,
                        "repository": nullable_string,
                        "server_url": nullable_string,
                        "checked_at": nullable_string,
                        "age_days": nullable_count,
                        "valid_until": nullable_string,
                        "tests": {"type": ["object", "null"]},
                        "blocking_warnings": nullable_count,
                        "retired_routes": {
                            "type": "array",
                            "items": retired_route_schema,
                        },
                        "routes": {"type": "array", "items": route_schema},
                        "selection": {**selection_schema, "type": ["object", "null"]},
                        "selection_sha256": nullable_string,
                        "contract_sha256": nullable_string,
                        "routes_sha256": nullable_string,
                    },
                    "required": [
                        "path",
                        "verdict",
                        "reason",
                        "result",
                        "origin",
                        "run_id",
                        "repository",
                        "server_url",
                        "checked_at",
                        "age_days",
                        "valid_until",
                        "tests",
                        "blocking_warnings",
                        "retired_routes",
                        "routes",
                        "selection",
                        "selection_sha256",
                        "contract_sha256",
                        "routes_sha256",
                    ],
                    "additionalProperties": True,
                },
            },
            "config": {"type": "string"},
            "selection": selection_schema,
            "repository": {
                "type": ["string", "null"],
                "description": "The repository whose records count; null when unknown, and the gate is then undecided.",
            },
            "server_url": nullable_string,
            "contract_sha256": nullable_string,
            "routes_sha256": nullable_string,
            "max_age_days": max_age_schema,
            "retirement_snapshot": {"type": "string"},
            "signature": {"type": "string"},
            "network_accessed": {"const": False},
        },
        [
            "decision",
            "reason_code",
            "why",
            "next",
            "records",
            "config",
            "selection",
            "repository",
            "server_url",
            "contract_sha256",
            "routes_sha256",
            "max_age_days",
            "retirement_snapshot",
            "signature",
            "network_accessed",
        ],
        "The CLI gate --json report. A gate pass means a fresh passing CI record matches this contract under this selection; it is not approval of a model, a budget, a merge or paid work.",
    )
    readonly_annotations = {
        "readOnlyHint": True,
        "destructiveHint": False,
        "openWorldHint": False,
    }
    return [
        {
            "name": "audit_source",
            "description": (
                "Audit literal model IDs in workspace source files for retirement "
                "and pricing verdicts, and check which SDK calls still break after "
                "the swap. Needs no benchmark config; makes no "
                "provider request. Cuts more than 25 references, findings or "
                "call_sites to the 25 most severe, most severe first; unresolved is "
                "cut to 25; pass all for every one."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": path_schema,
                    "all": {
                        "type": "boolean",
                        "description": (
                            "Return every reference and finding, as the CLI --all "
                            "does; without it a list of more than 25 is cut to "
                            "its 25 most severe, most severe first."
                        ),
                    },
                    "to": {
                        "type": "string",
                        "minLength": 1,
                        "description": (
                            "A model ID to judge every call of its provider "
                            "against, as the CLI --to does; without it each call "
                            "is judged against its own model or the named "
                            "replacement."
                        ),
                    },
                },
                "additionalProperties": False,
            },
            "outputSchema": error_or_audit,
            "annotations": {**readonly_annotations, "idempotentHint": True},
        },
        {
            "name": "validate_config",
            "description": "Validate a local benchmark config without provider access.",
            "inputSchema": {
                "type": "object",
                "properties": {"config": path_schema},
                "required": ["config"],
                "additionalProperties": False,
            },
            "outputSchema": error_or_validate,
            "annotations": readonly_annotations,
        },
        {
            "name": "dry_run_plan",
            "description": "Return a redacted local run and cost plan without provider access.",
            "inputSchema": {
                "type": "object",
                "properties": {"config": path_schema},
                "required": ["config"],
                "additionalProperties": False,
            },
            "outputSchema": error_or_dry_run,
            "annotations": readonly_annotations,
        },
        {
            "name": "run_preflight",
            "description": "Run a local preflight. Live provider requests require explicit paid-run confirmation.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config": path_schema,
                    "env_file": path_schema,
                    "confirm_paid_run": {"type": "boolean"},
                },
                "required": ["config"],
                "additionalProperties": False,
            },
            "outputSchema": error_or_run,
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "openWorldHint": True,
            },
        },
        {
            "name": "diff_baseline",
            "description": "Compare two saved local benchmark result files without provider access.",
            "inputSchema": {
                "type": "object",
                "properties": {"baseline": path_schema, "current": path_schema},
                "required": ["baseline", "current"],
                "additionalProperties": False,
            },
            "outputSchema": error_or_diff,
            "annotations": readonly_annotations,
        },
        {
            "name": "verify",
            "description": (
                "Report a proof-of-preflight record's integrity and freshness "
                "separately. Reads workspace files only; makes no provider "
                "request. An intact, fresh record is not approval."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"record": path_schema, "max_age_days": max_age_schema},
                "required": ["record"],
                "additionalProperties": False,
            },
            "outputSchema": error_or_verify,
            "annotations": {**readonly_annotations, "idempotentHint": True},
        },
        {
            "name": "gate",
            "description": (
                "Decide offline whether the workspace has a fresh passing CI "
                "record for its contract under the selection CI runs. Reads "
                "workspace files only; makes no provider request. A gate pass "
                "is not approval of a model, a budget, a merge or paid work."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config": path_schema,
                    "records": {"type": "array", "items": path_schema, "minItems": 1},
                    "max_age_days": max_age_schema,
                    "prompt": path_schema,
                    "tests": path_schema,
                    "environment": path_schema,
                    "migration_check": {"type": "boolean"},
                    "smoke": {"type": "boolean"},
                    "repository": {
                        "type": "string",
                        "minLength": 1,
                        "description": "OWNER/NAME of the workspace repository; default GITHUB_REPOSITORY. Records from any other repository do not count.",
                    },
                },
                "required": ["records"],
                "additionalProperties": False,
            },
            "outputSchema": error_or_gate,
            "annotations": {**readonly_annotations, "idempotentHint": True},
        },
        {
            "name": "migrate_plan",
            "description": (
                "Report which provider-named replacement applies to each retired "
                "or retiring model in a config, with the candidate config inline "
                "and redacted, and list in call_sites the workspace's Anthropic "
                "Messages calls in Python that use a replaced model (other SDKs and "
                "languages are not checked). Writes no file, runs no smoke and makes no "
                "provider request; approval is always missing. " + _MIGRATE_FOLLOW_UP
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"config": path_schema},
                "required": ["config"],
                "additionalProperties": False,
            },
            "outputSchema": error_or_migrate,
            "annotations": readonly_annotations,
        },
        {
            "name": "draft_contract",
            "description": (
                "Read the Python models under a workspace path (Pydantic, "
                "dataclass, TypedDict, Enum, Literal) or a JSON Schema file "
                "and return a draft output contract: the config inline, every "
                "rule with its source file:line, and what could not be "
                "inferred. Recorded responses can be added as pass fixtures. "
                "The code is read, never imported or run. Writes no file and "
                "makes no provider request; save the config yourself and have "
                "a person review it."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": path_schema,
                    "target": {
                        "type": "string",
                        "minLength": 1,
                        "description": "FILE or FILE:NAME relative to path, or a JSON Schema file relative to path; needed when the call sites name none or several models.",
                    },
                    "responses": {
                        **path_schema,
                        "description": "Workspace-relative file or folder of recorded model responses, used as pass fixtures (.jsonl is one response per line).",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            "outputSchema": error_or_draft,
            "annotations": {**readonly_annotations, "idempotentHint": True},
        },
    ]


def _resources() -> list[dict[str, Any]]:
    return [
        {
            "uri": SAFE_WORKFLOW_URI,
            "name": "safe-workflow",
            "title": "Safe LLM Preflight Workflow",
            "description": "No-spend-first workflow and explicit paid-run boundary.",
            "mimeType": "text/markdown",
        }
    ]


def _call(
    name: str,
    arguments: dict[str, Any],
    workspace: Path,
    metadata: dict[str, Any],
    *,
    standard: bool,
) -> dict[str, Any]:
    if name == "audit_source":
        audit = audit_source(
            _path(arguments.get("path", "."), workspace),
            today=today_utc(),
            to=arguments.get("to"),
        )
        everything = arguments.get("all", False)
        return _tool_result(
            _bounded_audit(audit, everything=everything),
            standard=standard,
            summary=_format_audit_source(audit).splitlines()[0],
        )
    if name == "validate_config":
        config = _readonly_config(_path(arguments["config"], workspace))
        validate_prompt_type(config)
        models = resolve_models(config)
        checks = [
            {"ok": False, "model": str(model["model"]), "message": message}
            for model in models
            if (message := doctor.native_request_error(config, models, model))
        ]
        return _tool_result(
            {
                "ok": not checks,
                "name": config.get("name"),
                "models": len(config.get("models", [])),
                "checks": checks,
            },
            standard=standard,
        )
    if name == "dry_run_plan":
        config = _readonly_config(_path(arguments["config"], workspace))
        validate_prompt_type(config)
        require_prompt_selection(config, config.get("profiles"))
        today = today_utc()
        plan = planning.dry_run_plan(config, today=today, pricing_evidence=True)
        return _tool_result(
            {
                "ok": not plan["budget_limits"]["violations"],
                **planning.dry_run_output(plan, today),
            },
            standard=standard,
        )
    if name == "migrate_plan":
        config_path = _path(arguments["config"], workspace)
        _readonly_config(config_path)
        report = migrate.build_report(config_path, today_utc(), source=workspace)
        _cap_migrate_calls(report)
        return _tool_result(
            report,
            standard=standard,
            summary=migrate.format_report(report).splitlines()[0],
        )
    if name == "draft_contract":
        responses = arguments.get("responses")
        report = contract_draft.build_report(
            _path(arguments["path"], workspace),
            arguments.get("target"),
            _path(responses, workspace) if responses is not None else None,
        )
        report["next_commands"] = []
        safe = _redact_text_only(report)
        leaked = _first_difference(report["config"], safe["config"])
        if leaked:
            return _tool_result(
                {
                    "error": f"the draft holds a value that looks like a secret at {leaked}; "
                    "no draft is returned. Run the CLI draft-contract on the workspace instead"
                },
                error=True,
                standard=standard,
            )
        return _tool_result(
            safe,
            standard=standard,
            summary=contract_draft.format_report(report).splitlines()[1],
            redact_keys=False,
        )
    if name == "diff_baseline":
        baseline = comparison.load_saved_result(
            _path(arguments["baseline"], workspace), "baseline"
        )
        current = comparison.load_saved_result(
            _path(arguments["current"], workspace), "current"
        )
        return _tool_result(
            comparison.compare_results(baseline, current), standard=standard
        )
    if name == "verify":
        record_path = _path(arguments["record"], workspace)
        report = verify_record(
            load_record(record_path),
            record_path,
            today_utc(),
            arguments.get("max_age_days", DEFAULT_MAX_AGE_DAYS),
            root=workspace,
        )
        summary = _format_verify(report, _verify_exit_code(report)).splitlines()[0]
        return _tool_result(report, standard=standard, summary=summary)
    if name == "gate":
        selection = _gate_selection(arguments)
        report = gate(
            _path(arguments.get("config", "benchmark.json"), workspace),
            [_path(item, workspace) for item in arguments["records"]],
            today_utc(),
            arguments.get("max_age_days", DEFAULT_MAX_AGE_DAYS),
            selection=selection,
            root=workspace,
            repository=arguments.get("repository"),
            environ=os.environ,
        )
        summary = _format_gate(report).splitlines()[0]
        return _tool_result(report, standard=standard, summary=summary)
    if name == "run_preflight":
        config_path = _path(arguments["config"], workspace)
        config = _config(config_path)
        validate_prompt_type(config)
        config["_source_config_path"] = str(config_path)
        live = bool(config.get("discovery")) or any(
            model.get("provider") != "mock" for model in config.get("models", [])
        )
        if live and arguments.get("confirm_paid_run") is not True:
            if standard:
                return _tool_result(
                    {
                        "error": (
                            "live preflight requires explicit user approval; retry "
                            "with confirm_paid_run set to true after approval"
                        )
                    },
                    error=True,
                    standard=True,
                )
            capabilities = metadata.get(
                "io.modelcontextprotocol/clientCapabilities", {}
            )
            if not isinstance(capabilities, dict) or "elicitation" not in capabilities:
                raise ProtocolError(
                    -32021, "missing required client capability: elicitation"
                )
            return {
                "resultType": "input_required",
                "inputRequests": {
                    "paid_run": {
                        "method": "elicitation/create",
                        "params": {
                            "mode": "form",
                            "message": "This preflight can make paid provider requests. Continue?",
                            "requestedSchema": {
                                "type": "object",
                                "properties": {"confirm": {"type": "boolean"}},
                                "required": ["confirm"],
                            },
                        },
                    }
                },
                "requestState": json.dumps(
                    {
                        key: arguments[key]
                        for key in ("config", "env_file")
                        if key in arguments
                    }
                ),
            }
        if live:
            planning.check_budget(config)
            env_path = _env_path(arguments, config_path, workspace, config)
            with _temporary_env(env_path):
                return _tool_result(run_benchmark(config), standard=standard)
        return _tool_result(run_benchmark(config), standard=standard)
    raise ValueError(f"unknown tool: {name}")


def _response(message: dict[str, Any], workspace: Path) -> dict[str, Any] | None:
    if "id" not in message:
        return None
    request_id = message["id"]
    try:
        method = message["method"]
        params = message.get("params", {})
        if not isinstance(params, dict):
            raise TypeError("params must be an object")
        era_metadata = params.get("_meta")
        standard = not (
            isinstance(era_metadata, dict)
            and "io.modelcontextprotocol/protocolVersion" in era_metadata
        )
        metadata = {} if standard or method == "initialize" else _meta(params)
        result: dict[str, Any]
        if method == "initialize":
            result = {
                "protocolVersion": STANDARD_PROTOCOL_VERSION,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "llm-preflight", "version": __version__},
                "instructions": (
                    "In a repository with no benchmark config, call audit_source "
                    "first and report its decision; `pass` means every "
                    "referenced model the retirement snapshot lists is active. "
                    "Rows of the workspace's models data file replace bundled "
                    "ones: when `models_data` is not null, report it, pass "
                    "`all: true` to audit_source, and report every model whose "
                    "`bundled_status` is `retired` or `retiring`, or whose "
                    "`data_source` is `overlay` without a `bundled_status`. "
                    "Report its `retirement_snapshot.valid_until`, the last day "
                    "before the oldest bundled row turns stale. "
                    "It covers only literal model IDs. "
                    "Report `coverage.unknown`, `runtime_built` and `skipped` "
                    "too: those models got no verdict. "
                    "An unknown model has `model: null`; its `path` and `line` "
                    "say where it is. "
                    "Report `call_sites` with a result of `still_breaks` or "
                    "`needs_review` too: an SDK call that needs more than the new "
                    "model ID. The check is advisory and reads only Anthropic "
                    "Messages calls in Python. "
                    "Use validate_config and dry_run_plan before a live run, and "
                    "report the dry_run_plan `retirements` decision: `fail` for a "
                    "retired model, `inconclusive` for a retiring model or a "
                    "stale snapshot row, or an `alias_unmapped`, and its "
                    "`retirements.snapshot.valid_until`, the last day the "
                    "selected rows are valid. "
                    "Report `pricing_warnings` too, including "
                    "`owner_price_ignored`: an owner price the bundled "
                    "snapshot replaced, so the cost figure is not the owner's. "
                    "For a retired model, migrate_plan reads the named "
                    "replacement without writing a file: " + _MIGRATE_FOLLOW_UP + " "
                    "Only call run_preflight for a paid config when the user "
                    "explicitly authorizes it and confirm_paid_run is true. "
                    "verify and gate check proof-of-preflight records offline; "
                    "a gate `pass` is not approval of a model, a budget, a "
                    "merge or paid work."
                ),
            }
        elif method == "ping":
            result = {}
        elif method == "server/discover":
            result = {
                "resultType": "complete",
                "supportedVersions": [PROTOCOL_VERSION],
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "llm-preflight", "version": __version__},
            }
        elif method == "tools/list":
            result = {"tools": _tools()}
            if not standard:
                result["resultType"] = "complete"
        elif method == "resources/list":
            result = {"resources": _resources()}
        elif method == "resources/read":
            if params.get("uri") != SAFE_WORKFLOW_URI:
                raise ProtocolError(-32602, "unknown resource URI")
            result = {
                "contents": [
                    {
                        "uri": SAFE_WORKFLOW_URI,
                        "mimeType": "text/markdown",
                        "text": SAFE_WORKFLOW,
                    }
                ]
            }
        elif method == "tools/call":
            name = str(params.get("name", ""))
            arguments = _arguments(name, params.get("arguments", {}))
            try:
                with model_data.applied(_workspace_overlay(name, workspace)):
                    result = _call(
                        name, arguments, workspace, metadata, standard=standard
                    )
            except ProtocolError:
                raise
            except Exception as exc:  # noqa: BLE001 - MCP tools must return errors
                result = _tool_result(
                    {"error": _relative_text(str(exc), workspace)},
                    error=True,
                    standard=standard,
                )
        else:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": "method not found"},
            }
        if not standard and method in {
            "server/discover",
            "tools/list",
            "resources/list",
            "resources/read",
        }:
            result.update(resultType="complete", ttlMs=0, cacheScope="private")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    except ProtocolError as exc:
        error: dict[str, Any] = {
            "code": exc.code,
            "message": _relative_text(str(exc), workspace),
        }
        if exc.data is not None:
            error["data"] = exc.data
        return {"jsonrpc": "2.0", "id": request_id, "error": error}
    except Exception as exc:  # noqa: BLE001 - a request must not kill stdio
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {
                "code": -32602,
                "message": redact_secrets(_relative_text(str(exc), workspace)),
            },
        }


def _print_error(code: int, message: str) -> None:
    error = {"code": code, "message": redact_secrets(message)}
    print(
        json.dumps({"jsonrpc": "2.0", "id": None, "error": error}),
        flush=True,
    )


def main(argv: list[str] | None = None, prog: str | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog=prog, description="Local LLM Preflight MCP server"
    )
    parser.add_argument("--workspace", type=Path, required=True)
    args = parser.parse_args(argv)
    workspace = args.workspace.resolve()
    if not workspace.is_dir():
        parser.error("--workspace must be a directory")
    for raw in sys.stdin:
        try:
            message = json.loads(raw)
        except Exception as exc:  # noqa: BLE001 - keep serving later requests
            _print_error(-32700, str(exc))
            continue
        try:
            if not isinstance(message, dict):
                _print_error(
                    -32600,
                    "batch requests are not supported"
                    if isinstance(message, list)
                    else "JSON-RPC message must be an object",
                )
                continue
            response = _response(message, workspace)
            if response is not None:
                print(
                    json.dumps(_redact_text_only(response), separators=(",", ":")),
                    flush=True,
                )
        except Exception as exc:  # noqa: BLE001 - keep serving later requests
            _print_error(-32700, str(exc))


if __name__ == "__main__":
    main()
