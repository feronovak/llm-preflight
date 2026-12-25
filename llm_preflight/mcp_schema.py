"""The MCP server's tool list: names, descriptions, schemas and annotations.

Data only, so that `tools/list` answers without loading what a call needs.
"""

from __future__ import annotations

from typing import Any

from . import constants

MAX_AGE_DAYS = 3650
MIGRATE_FOLLOW_UP = (
    "To check the candidate, save `candidate_config.config` beside the source "
    "config, then call `validate_config` and `dry_run_plan` on it, and run it "
    "only with explicit user approval: with `elicitation`, call `run_preflight` "
    "without `confirm_paid_run` and the server asks the user; other clients set "
    "`confirm_paid_run` once the user approved. "
    "`next_steps` uses CLI wording and `output` is not an accepted argument."
)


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


def tools() -> list[dict[str, Any]]:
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
            "result_path": {"type": "string"},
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
    max_age_schema = {"type": "integer", "minimum": 1, "maximum": MAX_AGE_DAYS}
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
            "description": "Run a local preflight. Live provider requests require explicit paid-run confirmation; their result is saved in results/ (result_path).",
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
                "provider request; approval is always missing. " + MIGRATE_FOLLOW_UP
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
