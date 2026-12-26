"""The MCP server's tool list: names, descriptions, schemas and annotations.

Data only, so that `tools/list` answers without loading what a call needs.
"""

from __future__ import annotations

from typing import Any

MAX_AGE_DAYS = 3650
MIGRATE_FOLLOW_UP = (
    "To check the candidate, save `candidate_config.config` beside the source "
    "config, then call `validate_config` and `dry_run_plan` on it, and run it "
    "only with explicit user approval: with `elicitation`, call `run_preflight` "
    "without `confirm_paid_run` and the server asks the user; other clients set "
    "`confirm_paid_run` once the user approved. "
    "`next_steps` uses CLI wording and `output` is not an accepted argument."
)

_STRING = {"type": "string"}
_BOOLEAN = {"type": "boolean"}
_ARRAY = {"type": "array"}
_OBJECT = {"type": "object"}
_COUNT = {"type": "integer", "minimum": 0}
_POSITIVE = {"type": "integer", "minimum": 1}
_NULLABLE_STRING = {"type": ["string", "null"]}
_NULLABLE_NUMBER = {"type": ["number", "null"]}
_NULLABLE_OBJECT = {"type": ["object", "null"]}
_DECISIONS = {"enum": ["fail", "inconclusive", "pass", "none"]}


def _output_schema(description: str, properties: dict[str, Any]) -> dict[str, Any]:
    """The top-level response fields. A tool error holds `error`, so no field
    is required; benchmark extensions are allowed."""
    return {
        "type": "object",
        "description": description,
        "properties": {"error": _STRING, **properties},
    }


def _path_input(description: str) -> dict[str, Any]:
    return {"type": "string", "minLength": 1, "description": description}


def tools() -> list[dict[str, Any]]:
    config_input = _path_input("Workspace-relative benchmark config file.")
    max_age_input = {
        "type": "integer",
        "minimum": 1,
        "maximum": MAX_AGE_DAYS,
        "description": "Days a record stays fresh; default 30.",
    }
    audit_output = _output_schema(
        "The CLI --audit-source --json object. decision is the worst retirement decision across references; none means no reference is in the retirement snapshot, or more have no snapshot row than have a verdict and none fails or is inconclusive. The decision is inconclusive when a selected file could not be read (or is over the size limit) or a folder could not be listed, unless a retired model makes it fail, and when no file was read. files_unreadable counts both. ok is true only when decision is pass.",
        {
            "root": _STRING,
            "network_accessed": {"const": False},
            "files_scanned": _COUNT,
            "file_selection": {"enum": ["git", "filesystem", "file"]},
            "file_selection_reason": {
                **_NULLABLE_STRING,
                "description": "Why Git did not select the files; null unless file_selection is filesystem.",
            },
            "files_unreadable": _COUNT,
            "references": _ARRAY,
            "coverage": {
                **_OBJECT,
                "description": "What the scan found over the full audit.",
            },
            "unresolved": {
                **_ARRAY,
                "description": "Models built at run time and values skipped at a model key.",
            },
            "findings": _ARRAY,
            "call_sites": {
                **_ARRAY,
                "description": "SDK calls checked against the model they move to; advisory.",
            },
            "call_summary": {
                **_OBJECT,
                "description": "Totals over every call; the four results add up to found.",
            },
            "ok": _BOOLEAN,
            "decision": _DECISIONS,
            "next_commands": _ARRAY,
            "retirement_snapshot": _OBJECT,
            "confidence": _STRING,
            "notes": _ARRAY,
            "models_data": _NULLABLE_STRING,
            "limit": {
                "type": ["integer", "null"],
                "description": "Entries shown per list; null when all was requested.",
            },
            "omitted": _OBJECT,
            "counts": {**_OBJECT, "description": "Totals over the full audit."},
        },
    )
    validate_output = _output_schema(
        "Validated local configuration summary.",
        {
            "ok": {
                **_BOOLEAN,
                "description": "False when a native request check refuses a planned request, or the profile selection or request plan is invalid; see checks.",
            },
            "name": {
                "type": ["string", "null", "number", "boolean", "object", "array"],
                "description": "Configured label, preserved as accepted JSON metadata.",
            },
            "models": _COUNT,
            "checks": {
                **_ARRAY,
                "description": "One entry per model a native request check refuses, or whose profile selection or request plan is invalid, as --doctor reports it; empty when ok is true.",
            },
        },
    )
    draft_output = _output_schema(
        "The CLI draft-contract --json object. ok is false when no single model could be drafted; config is then null. review_required is always true: the draft is for a person to review.",
        {
            "schema_version": _POSITIVE,
            "ok": _BOOLEAN,
            "review_required": {"const": True},
            "target": _NULLABLE_OBJECT,
            "candidates": _ARRAY,
            "consumer": _OBJECT,
            "rules": _ARRAY,
            "not_inferred": _ARRAY,
            "fixtures": _ARRAY,
            "conflicts": _ARRAY,
            "files": _OBJECT,
            "todo": _ARRAY,
            "config": _NULLABLE_OBJECT,
            "written": {"type": "null"},
            "next_commands": _ARRAY,
        },
    )
    migrate_output = _output_schema(
        "Retired-model migration report with an inline redacted candidate config.",
        {
            "schema_version": _POSITIVE,
            "kind": {"const": "migrate"},
            "decision": _DECISIONS,
            "models": _ARRAY,
            "call_sites": {
                "type": ["array", "null"],
                "description": "Anthropic Messages calls in Python in the workspace that use a replaced model, worst first, at most 25; advisory. Other SDKs and languages are not checked: warnings count the references left out.",
            },
            "call_sites_scan": _NULLABLE_OBJECT,
            "candidate_config": _NULLABLE_OBJECT,
            "plan": {"type": "null"},
            "approval": _OBJECT,
            "smoke": {"type": "null"},
            "paid_requests_made": {"const": 0},
            "warnings": _ARRAY,
            "next_steps": _ARRAY,
            "models_data": _NULLABLE_STRING,
        },
    )
    dry_run_output = _output_schema(
        "The CLI --dry-run plan with the pricing ledger: resolved models, request bound, cost estimate, pricing evidence, and retirement verdicts.",
        {
            "ok": _BOOLEAN,
            "models": _ARRAY,
            "requests": _COUNT,
            "possible_requests": _COUNT,
            "retry_max_attempts": _POSITIVE,
            "estimated_cost_usd": _NULLABLE_NUMBER,
            "maximum_estimated_cost_usd": _NULLABLE_NUMBER,
            "budget_limits": _OBJECT,
            "pricing_ledger": _ARRAY,
            "pricing_fingerprint": _STRING,
            "pricing_warnings": _ARRAY,
            "pricing_coverage": _OBJECT,
            "retirements": _OBJECT,
            "models_data": _NULLABLE_STRING,
            "benchmark": {"description": "Configured benchmark name."},
            "tests": _ARRAY,
            "test_breakdown": _ARRAY,
            "configuration_warnings": _ARRAY,
            "presets": _ARRAY,
            "request": _OBJECT,
            "save_responses": {"description": "Configured response retention."},
            "stop_on": {"description": "Configured stop condition."},
        },
    )
    run_output = _output_schema(
        "Completed local preflight evidence. A decision of inconclusive is not approval.",
        {"result_path": _STRING, "models": _ARRAY, "decision": _OBJECT},
    )
    diff_output = _output_schema(
        "Comparison of two saved local result artifacts.",
        {"ok": _BOOLEAN, "models": _ARRAY},
    )
    record_results = {"enum": ["PASSED", "WARNED", "FAILED", None]}
    verify_output = _output_schema(
        "The CLI verify --json report. Integrity and freshness are separate; neither is approval, and the signature is not checked here.",
        {
            "record": _STRING,
            "result": record_results,
            "integrity": _OBJECT,
            "routes": _ARRAY,
            "freshness": _OBJECT,
            "retirement_snapshot": _STRING,
            "origin": {"enum": ["github-actions", "local", None]},
            "repository": _NULLABLE_STRING,
            "server_url": _NULLABLE_STRING,
            "url": _NULLABLE_STRING,
            "signature": _STRING,
        },
    )
    gate_output = _output_schema(
        "The CLI gate --json report. A gate pass means a fresh passing CI record matches this contract under this selection; it is not approval of a model, a budget, a merge or paid work.",
        {
            "decision": {"enum": ["pass", "blocked", "undecided"]},
            "reason_code": {
                "enum": [
                    "fresh_pass",
                    "no_record",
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
                    "config_error",
                    "record_error",
                    "repository_unknown",
                ]
            },
            "why": _STRING,
            "next": _ARRAY,
            "records": _ARRAY,
            "config": _STRING,
            "selection": _OBJECT,
            "repository": {
                **_NULLABLE_STRING,
                "description": "The repository whose records count; null when unknown, and the gate is then undecided.",
            },
            "server_url": _NULLABLE_STRING,
            "contract_sha256": _NULLABLE_STRING,
            "routes_sha256": _NULLABLE_STRING,
            "max_age_days": _POSITIVE,
            "retirement_snapshot": _STRING,
            "signature": _STRING,
            "network_accessed": {"const": False},
        },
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
                    "path": _path_input(
                        "Workspace-relative file or folder; default the workspace."
                    ),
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
            "outputSchema": audit_output,
            "annotations": {**readonly_annotations, "idempotentHint": True},
        },
        {
            "name": "validate_config",
            "description": "Validate a local benchmark config without provider access.",
            "inputSchema": {
                "type": "object",
                "properties": {"config": config_input},
                "required": ["config"],
                "additionalProperties": False,
            },
            "outputSchema": validate_output,
            "annotations": readonly_annotations,
        },
        {
            "name": "dry_run_plan",
            "description": "Return a redacted local run and cost plan without provider access.",
            "inputSchema": {
                "type": "object",
                "properties": {"config": config_input},
                "required": ["config"],
                "additionalProperties": False,
            },
            "outputSchema": dry_run_output,
            "annotations": readonly_annotations,
        },
        {
            "name": "run_preflight",
            "description": "Run a local preflight. Live provider requests require explicit paid-run confirmation; their result is saved in results/ (result_path).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config": config_input,
                    "env_file": _path_input(
                        "Workspace-relative env file with provider keys for a live run; default the one the config resolves."
                    ),
                    "confirm_paid_run": {
                        "type": "boolean",
                        "description": "True only after the user approved the paid requests; with elicitation, leave it out and the server asks.",
                    },
                },
                "required": ["config"],
                "additionalProperties": False,
            },
            "outputSchema": run_output,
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
                "properties": {
                    "baseline": _path_input(
                        "Workspace-relative saved result to compare against."
                    ),
                    "current": _path_input("Workspace-relative saved result to judge."),
                },
                "required": ["baseline", "current"],
                "additionalProperties": False,
            },
            "outputSchema": diff_output,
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
                "properties": {
                    "record": _path_input("Workspace-relative attested record file."),
                    "max_age_days": max_age_input,
                },
                "required": ["record"],
                "additionalProperties": False,
            },
            "outputSchema": verify_output,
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
                    "config": _path_input(
                        "Workspace-relative config the records must match; default benchmark.json."
                    ),
                    "records": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "minItems": 1,
                        "description": "Workspace-relative record files or folders.",
                    },
                    "max_age_days": max_age_input,
                    "prompt": _path_input("The --prompt selection CI runs."),
                    "tests": _path_input("The --tests selection CI runs."),
                    "environment": _path_input("The --environment CI runs."),
                    "migration_check": {
                        "type": "boolean",
                        "description": "True when CI runs --migration-check; not with prompt or tests.",
                    },
                    "smoke": {
                        "type": "boolean",
                        "description": "True when CI runs --smoke.",
                    },
                    "repository": _path_input(
                        "OWNER/NAME of the workspace repository; default GITHUB_REPOSITORY. Records from any other repository do not count."
                    ),
                },
                "required": ["records"],
                "additionalProperties": False,
            },
            "outputSchema": gate_output,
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
                "provider request; approval is always missing. " + MIGRATE_FOLLOW_UP
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"config": config_input},
                "required": ["config"],
                "additionalProperties": False,
            },
            "outputSchema": migrate_output,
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
                    "path": _path_input(
                        "Workspace-relative file or folder holding the models."
                    ),
                    "target": _path_input(
                        "FILE or FILE:NAME relative to path, or a JSON Schema file relative to path; needed when the call sites name none or several models."
                    ),
                    "responses": _path_input(
                        "Workspace-relative file or folder of recorded model responses, used as pass fixtures (.jsonl is one response per line)."
                    ),
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            "outputSchema": draft_output,
            "annotations": {**readonly_annotations, "idempotentHint": True},
        },
    ]
