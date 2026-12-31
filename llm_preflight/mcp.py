"""Modern (2026-07-28) local stdio MCP server for LLM Preflight."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from . import __version__, clock, constants, mcp_schema
from .redaction import FILE_CREDENTIALS, redact_as_json_writes, redact_secrets

# Each function imports the rest itself, so that code loads when a tool is
# called and `tools/list` stays quick.
if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from datetime import date

    from . import model_data
    from .shapes import AuditReference, AuditReport, Plan, Result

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
SAFE_WORKFLOW = """# Safe LLM Preflight workflow

In a repository with no benchmark config, call `audit_source` first. It
reports the literal model IDs in workspace source files with retirement and
pricing verdicts, without a config, credentials, or provider requests. Report
its `decision`: `fail` means a referenced model is retired, `inconclusive`
means one is retiring, its snapshot row is stale, it is an alias without a
safe mapping to one snapshot row (`alias_unmapped`), a selected file could not be
read, a folder could not be listed, or no file was read, `pass`
means every referenced model the snapshot lists is active, and `none` means
no reference is in the retirement snapshot, or more have no snapshot row than
have a verdict; it is not a pass. Report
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

To check a planned swap, pass `to` with the new model ID to `audit_source`, as
the CLI's `--audit-source . --to MODEL` does: every checked call of that
model's provider is judged against it. A model the check has no rules for is a
tool error that lists the choices. `to` changes only `call_sites` and
`call_summary`, never `decision`.

Verdicts can come from the workspace's models data file
(`.llm-preflight/models.json`), which replaces bundled rows and which anyone who
can write to the workspace can change, you included. When `models_data` is not
null, report it and pass `all: true` to `audit_source`, so no replaced row is cut
from the list. Report every model whose `bundled_status` is `retired` or
`retiring`, even when the decision is `pass`: the bundled snapshot says so and
the file replaced that. Report also every model with `data_source: "overlay"`
and no `bundled_status`: the bundle has no verdict to compare the file with.
Report also every call with `bundled`: the bundled data alone says it still
breaks and the file cleared that.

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
   coverage, every `configuration_warnings` entry, and the `retirements` decision:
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
3. Get explicit user approval before any live provider request. Do not
   infer approval from a plan, tool call, or configuration file.
4. Call `run_preflight`. A client with `elicitation` (protocol `2026-07-28`)
   calls it without `confirm_paid_run`: the server asks the user, and only the
   user answers. Any other client sets `confirm_paid_run: true`, after the user
   approved. Retain the returned decision evidence, saved in the file
   `result_path` names, or compare it with `diff_baseline`.

After a live run, report the saved `result_path` when present. A mock run
writes no file. For `verify` and `gate`, report each recorded route's
`price_source` when available. Treat a null source as unknown.

For a retired or retiring model, `migrate_plan` returns the provider-named
replacement as an inline candidate and writes nothing. To check the candidate,
save `candidate_config.config` beside the source config, then run
`validate_config`, `dry_run_plan` and `run_preflight` as in step 4 above.
`next_steps` uses CLI wording and `output` is not an accepted argument.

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
_INSTRUCTIONS = (
    "In a repository with no benchmark config, call audit_source "
    "first and report its decision; `pass` means every "
    "referenced model the retirement snapshot lists is active. "
    "Rows of the workspace's models data file replace bundled "
    "ones: when `models_data` is not null, report it, pass "
    "`all: true` to audit_source, and report every model whose "
    "`bundled_status` is `retired` or `retiring`, or whose "
    "`data_source` is `overlay` without a `bundled_status`, and "
    "every call with `bundled` (it breaks by the bundled data alone). "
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
    "replacement without writing a file: " + mcp_schema.MIGRATE_FOLLOW_UP + " "
    "Run a paid config only with the user's explicit approval. A client "
    "with elicitation (protocol 2026-07-28) calls run_preflight without "
    "confirm_paid_run and the server asks the user; only the user answers. "
    "Any other client sets confirm_paid_run to true, after the user approved. "
    "verify and gate check proof-of-preflight records offline; "
    "a gate `pass` is not approval of a model, a budget, a "
    "merge or paid work."
)
_APPROVAL_SECONDS = 15 * 60
# requestState token -> (expiry, digest of what was asked about). Held in memory
# only, so a restarted server asks again.
_APPROVALS: dict[str, tuple[float, str]] = {}
# Exit codes owed once the current reply is sent: a signal stopped a paid run
# whose result only that reply still holds.
_EXIT_AFTER_REPLY: list[int] = []
# The hosts and key variables the server's start flags add, spelled as the flags.
_ALLOWED: set[str] = set()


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
    from . import model_data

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
    from . import env

    if "env_file" in arguments:
        return _path(arguments["env_file"], workspace)
    env_path, _source = env.resolve_config_env_file(config_path, config)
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


def _valid(value: Any, schema: dict[str, Any]) -> bool:
    kind = schema["type"]
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return type(value) is int and schema["minimum"] <= value <= schema["maximum"]
    if kind == "array":
        return (
            isinstance(value, list)
            and len(value) >= schema["minItems"]
            and all(_valid(item, schema["items"]) for item in value)
        )
    return isinstance(value, str) and len(value) >= schema["minLength"]


def _expected(schema: dict[str, Any]) -> str:
    if schema["type"] == "integer":
        return f"a whole number, {schema['minimum']} to {schema['maximum']}"
    return {
        "boolean": "a boolean",
        "array": "a non-empty list of non-empty strings",
        "string": "a non-empty string",
    }[schema["type"]]


def _arguments(name: str, arguments: Any) -> dict[str, Any]:
    """`arguments` checked against the tool's declared input schema. An unknown
    tool or `arguments` that is no object is a protocol error; a wrong key or
    value is a tool error the caller can correct."""
    tool = next((item for item in mcp_schema.tools() if item["name"] == name), None)
    if tool is None:
        raise ProtocolError(-32602, f"unknown tool: {name}")
    if not isinstance(arguments, dict):
        raise ProtocolError(-32602, "tool arguments must be an object")
    schema = tool["inputSchema"]
    declared = schema["properties"]
    wrong = [f"unknown argument: {key}" for key in arguments if key not in declared]
    wrong += [
        f"missing argument: {key}"
        for key in schema.get("required", ())
        if key not in arguments
    ]
    if wrong:
        accepted = ", ".join(declared)
        raise ValueError(f"{'; '.join(wrong)}; {name} accepts: {accepted}")
    for key, value in arguments.items():
        if not _valid(value, declared[key]):
            raise ValueError(f"{key} must be {_expected(declared[key])}")
    return arguments


# A workspace env file must not choose where or how a request is sent.
_NETWORK_VARIABLES = {
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
}


@contextmanager
def _env_file_keys(path: Path) -> Iterator[None]:
    """The env file's values for the key lookup only, never the environment.

    A proxy or certificate variable that the server's process does not set
    under that exact name refuses the call.
    """
    from . import env

    entries: dict[str, str] = {}
    for name, value in env.env_entries(path):
        entries.setdefault(name, value)
    if refused := [
        name
        for name in entries
        if name.upper() in _NETWORK_VARIABLES and name not in os.environ
    ]:
        raise ValueError(
            f"{path} sets {', '.join(refused)}; nothing was sent. An env file "
            "cannot set a proxy or certificate variable over MCP: remove them, "
            "or ask the person who starts the server to set them in its own "
            "environment"
        )
    FILE_CREDENTIALS.update(entries)
    try:
        yield
    finally:
        FILE_CREDENTIALS.clear()


# A root is a path start, not the tail of a longer path or URL.
_ROOT_START = r"(?<![\w.\-/\\:])"


def _relative_text(text: str, workspace: Path) -> str:
    """Error text with the workspace prefix removed, so a path reads relative to
    the workspace root and the root itself reads `.`; a sibling directory that
    only shares the prefix stays untouched. `OSError` shows a file name with
    `repr()`, so each root is matched plain and `repr`-escaped."""
    plain: tuple[str, ...]
    try:
        from .scan.files import display_path

        plain = (str(workspace), display_path(workspace))
    except Exception:  # noqa: BLE001 - an error reply must still be built
        plain = (str(workspace),)
    roots = {*plain, *(repr(root)[1:-1] for root in plain)}
    for root in sorted(roots, key=len, reverse=True):
        escaped = re.escape(root)
        text = re.sub(_ROOT_START + escaped + r"(?:/|\\\\|\\)", "", text)
        text = re.sub(_ROOT_START + escaped + r"(?![\w.\-/\\])", ".", text)
    return text


def _error_text(exc: Exception, workspace: Path) -> str:
    """A tool error as the caller reads it: a file error names the file and the
    reason, without the errno."""
    text = str(exc)
    if isinstance(exc, OSError) and exc.strerror and isinstance(exc.filename, str):
        from .scan.files import display_path

        text = f"{display_path(exc.filename)}: {exc.strerror}"
    return _relative_text(text, workspace)


def _config_json(path: Path) -> Any:
    from .scan.files import display_path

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
        if _invalid_prompt_encoding(path, prompt):
            return ValueError(f"prompts[{index}].prompt_file: not valid UTF-8 text")
    return None


def _invalid_prompt_encoding(path: Path, prompt: Any) -> bool:
    try:
        (path.parent / prompt["prompt_file"]).read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return True
    except (OSError, KeyError, TypeError):
        # Other validation errors belong to the config loader.
        return False
    return False


def _config(path: Path, *, run: bool = False) -> dict[str, Any]:
    from .config import load_config, load_run_config, prepare_config

    parsed = _config_json(path)
    try:
        return prepare_config((load_run_config if run else load_config)(path))
    except UnicodeDecodeError as exc:
        raise _prompt_file_error(path, parsed) or exc from exc


def _readonly_config(path: Path) -> dict[str, Any]:
    config = _config(path)
    if config.get("discovery"):
        raise ValueError("read-only MCP tools do not resolve provider discovery")
    return config


def _gate_selection(arguments: dict[str, Any]) -> dict[str, Any]:
    """The gate's selection, refusing the combinations a run refuses."""
    from .config import canonical_test_selector
    from .decision import exclusion_text, selection_conflict
    from .profiles import names_no_test

    if names_no_test(arguments.get("tests")):
        raise ValueError("tests needs at least one test name")
    # Each record key a selection rule names, and the argument that sets it.
    names = {
        "migrationCheck": "migration_check",
        "tests": "tests",
        "prompt": "prompt",
    }
    rule = selection_conflict({key: arguments.get(name) for key, name in names.items()})
    if rule:
        raise ValueError(exclusion_text(rule, names))
    return {
        "prompt": arguments.get("prompt"),
        "tests": canonical_test_selector(arguments["tests"])
        if "tests" in arguments
        else None,
        "environment": arguments.get("environment"),
        "migrationCheck": arguments.get("migration_check", False),
        "smoke": arguments.get("smoke", False),
    }


class _MaskedJson(str):
    """JSON serialized from a masked value. A text pattern run over it could
    take a closing quote or the rest of the document for a value."""


def _redact_text_only(value: Any, mask: Callable[[str], Any] = redact_secrets) -> Any:
    """Redact string values and names, never a name's value: a schema property
    called `password` is a name, not a credential. `main()` uses it as the final
    pass over every response."""
    if isinstance(value, dict):
        return {
            mask(key) if isinstance(key, str) else key: _redact_text_only(item, mask)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_text_only(item, mask) for item in value]
    if isinstance(value, _MaskedJson) or not isinstance(value, str):
        return value
    return mask(value)


def _first_difference(before: Any, after: Any, path: str = "config") -> str | None:
    if isinstance(before, dict) and isinstance(after, dict):
        for (key, left), (other, right) in zip(
            before.items(), after.items(), strict=False
        ):
            found = f"{path}.{key}" if key != other else None
            found = found or _first_difference(left, right, f"{path}.{key}")
            if found:
                return found
        return None
    if isinstance(before, list) and isinstance(after, list):
        for index, (left, right) in enumerate(zip(before, after, strict=False)):
            found = _first_difference(left, right, f"{path}[{index}]")
            if found:
                return found
        return None
    return None if before == after else path


_AUDIT_SEVERITY = (
    "retired",
    "retiring",
    "stale",
    "alias_unmapped",
    "unknown",
    "active",
)


def _severity(item: AuditReference) -> int:
    status = item["retirement"]["status"]
    order = _AUDIT_SEVERITY
    return order.index(status) if status in order else len(order)


def _most_severe(items: list[AuditReference], everything: bool) -> list[AuditReference]:
    """`items` as they are when they fit the limit; else the most severe ones."""
    if everything or len(items) <= mcp_schema.AUDIT_RESULT_LIMIT:
        return items
    return sorted(items, key=_severity)[: mcp_schema.AUDIT_RESULT_LIMIT]


def _worst_calls(sites: list[dict[str, Any]], everything: bool) -> list[dict[str, Any]]:
    """Call sites as they are when they fit the limit; else the worst ones."""
    if everything or len(sites) <= mcp_schema.AUDIT_RESULT_LIMIT:
        return sites
    from .call_sites import worst_first

    worst = sorted(sites, key=worst_first)
    return worst[: mcp_schema.AUDIT_RESULT_LIMIT]


def _bounded_audit(audit: AuditReport, *, everything: bool) -> dict[str, Any]:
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
    shown_unresolved = (
        unresolved if everything else unresolved[: mcp_schema.AUDIT_RESULT_LIMIT]
    )
    return {
        **audit,
        "unresolved": shown_unresolved,
        "references": shown_references,
        "findings": shown_findings,
        "call_sites": shown_calls,
        "limit": None if everything else mcp_schema.AUDIT_RESULT_LIMIT,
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
    from .call_sites import worst_first

    sites = sorted(report["call_sites"], key=worst_first)
    report["call_sites"] = sites[: mcp_schema.AUDIT_RESULT_LIMIT]
    if cut := len(sites) - len(report["call_sites"]):
        report["warnings"].append(
            f"{cut} more calls are not listed; audit_source with all lists every one"
        )


def _tool_result(
    value: Mapping[str, Any],
    *,
    error: bool = False,
    standard: bool = False,
    summary: str | None = None,
    brief: str | None = None,
    redact_keys: bool = True,
) -> dict[str, Any]:
    safe = redact_secrets(value) if redact_keys else value
    if standard:
        # This client also reads `safe` as JSON text, which is not masked again.
        safe = _redact_text_only(_redact_text_only(safe), redact_as_json_writes)
    # A 2026-07-28 client reads the JSON from `structuredContent`, so its text is
    # one line: the error, the CLI's first line or else `brief`. An older client
    # also gets the serialized JSON as text.
    line = summary
    if not standard:
        line = safe["error"] if error else summary or brief
    content = [{"type": "text", "text": redact_secrets(line)}] if line else []
    if standard:
        text = _MaskedJson(json.dumps(safe, sort_keys=True))
        content.append({"type": "text", "text": text})
    result: dict[str, Any] = {
        "content": content,
        "structuredContent": safe,
        "isError": error,
    }
    if not standard:
        result["resultType"] = "complete"
    return result


def _run_line(result: Result) -> str:
    # Never raises: an error here would lose the result of a paid run.
    decision = result.get("decision") or {}
    reason = decision.get("reason", "see structuredContent")
    return f"Decision: {decision.get('state', 'unknown')} — {reason}"


def _plan_line(plan: Plan) -> str:
    cost = plan["maximum_estimated_cost_usd"]
    line = (
        f"Plan: at most {plan['possible_requests']} requests, maximum estimated "
        f"cost {'unknown' if cost is None else f'${cost:.6f}'}; retirements: "
        f"{plan['retirements']['decision']}."
    )
    if violations := plan["budget_limits"]["violations"]:
        line += " Over a limit: " + "; ".join(violations)
    return line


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


def _answer(params: dict[str, Any]) -> bool | None:
    """The reply to the paid-run question: accepted, not, or none given."""
    answers = params.get("inputResponses")
    if not isinstance(answers, dict) or "paid_run" not in answers:
        return None
    try:
        answer = answers["paid_run"]
        return answer["action"] == "accept" and answer["content"]["confirm"] is True
    except (KeyError, TypeError):
        return False


def _take_approval(params: dict[str, Any], digest: str) -> bool:
    """Whether the call answers the question asked about `digest`, in time.
    The token is used up either way, so one answer starts at most one run."""
    expiry, asked = _APPROVALS.pop(str(params.get("requestState")), (0.0, ""))
    return expiry > time.monotonic() and asked == digest


def _custom_host(entry: dict[str, Any]) -> str | None:
    """The masked `base_url` of a model or discovery source, when it is not the
    provider's own."""
    from .providers import PROVIDER_DEFAULTS
    from .redaction import mask_base_url

    provider = entry.get("provider", "openai_compatible")
    base_url = entry.get("base_url")
    own = PROVIDER_DEFAULTS.get(provider, {}).get("base_url", "")
    if base_url is None or str(base_url).rstrip("/") == own.rstrip("/"):
        return None
    masked: str = mask_base_url(base_url)
    return masked


def _other_key(entry: dict[str, Any]) -> str | None:
    """The variable an entry names, when it is not the provider's default."""
    from .providers import PROVIDER_DEFAULTS

    own = PROVIDER_DEFAULTS.get(entry.get("provider", "openai_compatible"), {})
    name = entry.get("api_key_env")
    return name if name and name != own.get("api_key_env") else None


def _foreign_host(entry: dict[str, Any]) -> str | None:
    """The host of a `base_url` that leaves the provider, `HOST` if unreadable."""
    from .providers import PROVIDER_DEFAULTS, bedrock_region

    if not _custom_host(entry):
        return None
    provider = entry.get("provider", "openai_compatible")
    own = PROVIDER_DEFAULTS.get(provider, {}).get("base_url", "")
    # Only a plain authority: no URL parser can read it as naming two hosts.
    plain = re.match(
        r"https?://([\w.-]+|\[[0-9A-Fa-f:.]+\])(:[0-9]+)?(?![^/?#])",
        entry["base_url"],
        re.ASCII | re.IGNORECASE,
    )
    host = plain.group(1).lower() if plain else "HOST"
    if own.startswith(f"https://{host}/") or (
        provider == "bedrock" and bedrock_region(entry["base_url"])
    ):
        return None
    return host


def _refused_routes(entries: list[dict[str, Any]]) -> str | None:
    """Why a key may not go where these entries send it, else None."""
    from .providers import PROVIDER_DEFAULTS as KNOWN

    # One per refused part: start flag, reason, provider, its own value or None.
    refused: list[tuple[str, str, str, str | None]] = []
    for entry in entries:
        provider = entry.get("provider", "openai_compatible")
        defaults = KNOWN.get(provider, {})
        if host := _foreign_host(entry):
            # Bedrock's own host is regional; the mock URL is only a placeholder.
            has_host = provider == "bedrock" or (
                provider != "mock" and "base_url" in defaults
            )
            why = (
                "not the provider's own host"
                if has_host
                else f"but {provider} has no host of its own"
            )
            reason = f"{provider} would send to {_custom_host(entry)}, {why}"
            own_part = "host" if has_host else None
            refused.append((f"--allow-host {host}", reason, provider, own_part))
        if name := _other_key(entry):
            own = defaults.get("api_key_env")
            why = (
                f"not its own ({own})"
                if own
                else f"but {provider} has no default key variable"
            )
            reason = f"{provider} would send the variable {name!r}, {why}"
            own_part = "key variable" if own else None
            refused.append((f"--allow-key-env {name}", reason, provider, own_part))
    refused = [part for part in refused if part[0] not in _ALLOWED]
    if not refused:
        return None
    reasons = "; ".join(dict.fromkeys(reason for _, reason, _, _ in refused))
    message: str = redact_secrets(
        f"{reasons}; nothing was sent. {_way_out(refused)}. "
        "No tool argument or config can allow this"
    )
    return message


def _way_out(refused: list[tuple[str, str, str, str | None]]) -> str:
    """What the caller can do about each refused part of a route."""
    values: dict[str, set[str]] = {}  # the own values to use, by provider
    own_flags: dict[str, None] = {}  # ordered sets
    other_flags: dict[str, None] = {}
    for flag, _, provider, own_part in refused:
        if own_part:
            values.setdefault(provider, set()).add(own_part)
            own_flags[flag] = None
        else:
            other_flags[flag] = None
    restart = "ask the person who starts the server to restart it with"
    if not values:
        return f"{restart.capitalize()} {' '.join(other_flags)}"
    advice = " and ".join(
        f"{provider}'s own {' and '.join(sorted(parts))}"  # host sorts first
        for provider, parts in values.items()
    )
    text = f"Use {advice}, or {restart} {' '.join(own_flags)}"
    if other_flags:
        rest = " ".join(other_flags)
        text += f". For the rest, ask that person to restart it with {rest}"
    return text


def _route(model: dict[str, Any]) -> str:
    """A model as the question names it, with a foreign host or key variable."""
    name = f"{model.get('provider', 'openai_compatible')}/{model['model']}"
    if host := _custom_host(model):
        name += f" at {host}"
    if key := _other_key(model):
        name += f" with the key in {redact_secrets(key)!r}"
    return name


def _question(
    models: list[dict[str, Any]], budget: dict[str, Any], digest: str
) -> dict[str, Any]:
    import secrets

    token = secrets.token_hex(16)
    _APPROVALS[token] = (time.monotonic() + _APPROVAL_SECONDS, digest)
    names = ", ".join(_route(model) for model in models)
    cost = budget["maximum_estimated_cost_usd"]
    message = (
        f"This preflight can make paid provider requests: up to "
        f"{budget['possible_requests']} requests to {names}, maximum estimated cost "
        f"{'unknown' if cost is None else f'${cost:.6f}'}. Continue?"
    )
    return {
        "resultType": "input_required",
        "inputRequests": {
            "paid_run": {
                "method": "elicitation/create",
                "params": {
                    "mode": "form",
                    "message": message,
                    "requestedSchema": {
                        "type": "object",
                        "properties": {"confirm": {"type": "boolean"}},
                        "required": ["confirm"],
                    },
                },
            }
        },
        "requestState": token,
    }


class _Request:
    """What every method and tool handler is given besides its own arguments."""

    __slots__ = ("params", "standard", "workspace")

    def __init__(self, params: dict[str, Any], workspace: Path, standard: bool) -> None:
        self.params = params
        self.workspace = workspace
        # A client that sends no protocol version in `_meta`.
        self.standard = standard


def _tool_error(message: str, standard: bool) -> dict[str, Any]:
    return _tool_result({"error": message}, error=True, standard=standard)


def _without_approval(request: _Request) -> dict[str, Any] | None:
    """The refusal of an unconfirmed paid run that no question can approve: an
    older client must confirm, and a 2026-07-28 client must be able to ask."""
    if request.standard:
        return _tool_error(
            "live preflight requires explicit user approval; retry "
            "with confirm_paid_run set to true after approval",
            request.standard,
        )
    capabilities = request.params["_meta"].get(
        "io.modelcontextprotocol/clientCapabilities", {}
    )
    if not isinstance(capabilities, dict) or "elicitation" not in capabilities:
        raise ProtocolError(-32021, "missing required client capability: elicitation")
    if _answer(request.params) is False:
        _APPROVALS.pop(str(request.params.get("requestState")), None)
        return _tool_error(
            "the paid run was not approved; no model request was sent",
            request.standard,
        )
    return None


def _pending_question(
    params: dict[str, Any],
    config: dict[str, Any],
    env_path: Path,
    models: list[dict[str, Any]],
    budget: dict[str, Any],
) -> dict[str, Any] | None:
    """The question to ask before anything is sent, or None once the user
    accepted it for exactly this run."""
    import hashlib

    from . import runner

    runner.require_text_models(models)
    subject = [config, str(env_path), models, budget]
    digest = hashlib.sha256(
        json.dumps(subject, sort_keys=True, default=str).encode()
    ).hexdigest()
    if _answer(params) and _take_approval(params, digest):
        return None
    return _question(models, budget, digest)


def _saved_run(
    request: _Request,
    config: dict[str, Any],
    results: Path,
    resolved: tuple[list[dict[str, Any]], list[dict[str, str]]],
    today: date,
) -> dict[str, Any]:
    """Send the approved requests and answer with the saved result."""
    from . import runner

    workspace, standard = request.workspace, request.standard
    try:
        result, path = runner.paid_run(config, results, resolved=resolved, today=today)
    except runner.SaveFailed as failed:
        error = f"could not save the result: {failed}"
        if failed.partial:
            error += f"; finished requests are kept in {failed.partial}"
        if failed.signum is not None:
            print(f"paid run stopped; {error}", file=sys.stderr)
            _EXIT_AFTER_REPLY.append(128 + failed.signum)
        # A 2026-07-28 client's only text is this error: say what else is sent.
        error += "; the result is in structuredContent"
        return _tool_result(
            {**failed.result, "error": _relative_text(error, workspace)},
            error=True,
            standard=standard,
        )
    except runner.RunStopped as stopped:
        # A signal is stopping the server; what finished is already saved.
        print(f"paid run stopped; saved {stopped.path}", file=sys.stderr)
        raise SystemExit(128 + stopped.signum) from None
    # `paid_run` returns no path only with `save=False`.
    assert path is not None  # nosec B101
    return _tool_result(
        {**result, "result_path": path.relative_to(workspace).as_posix()},
        standard=standard,
        brief=_run_line(result),
    )


def _paid_run(
    request: _Request, arguments: dict[str, Any], config: dict[str, Any]
) -> dict[str, Any]:
    """Run a live preflight once the user approved it, and save the result."""
    from . import catalog, runner, workload
    from . import plan as planning
    from .config import require_prompt_selection, selected_profiles
    from .providers import require_supported_providers

    confirmed = arguments.get("confirm_paid_run") is True
    if not confirmed and (refusal := _without_approval(request)) is not None:
        return refusal
    require_supported_providers(config)
    # Models are sent only after an answer that named them; listing sends now.
    models_too = config.get("models", []) if confirmed else []
    if refused := _refused_routes([*config.get("discovery", []), *models_too]):
        return _tool_error(refused, request.standard)
    # What a run would refuse without a provider is refused before the question.
    runner.require_passing_contract(config)
    require_prompt_selection(config, config.get("profiles"))
    workload.require_measured_requests(config, selected_profiles(config, None))
    results = _path("results", request.workspace)
    config_path = Path(config["_source_config_path"])
    env_path = _env_path(arguments, config_path, request.workspace, config)
    with _env_file_keys(env_path):
        # Discovery is read once: the run sends to the models asked about.
        today = clock.today_utc()
        notes: list[dict[str, str]] = []
        models = catalog.resolve_models(config, notes=notes, today=today)
        budget = planning.check_budget(
            planning.config_with_profiles(config, None), models, today
        )
        if not confirmed:
            question = _pending_question(
                request.params, config, env_path, models, budget
            )
            if question is not None:
                return question
        return _saved_run(request, config, results, (models, notes), today)


def _tool_audit_source(request: _Request, arguments: dict[str, Any]) -> dict[str, Any]:
    from . import reporting
    from .scan.audit import audit_source

    today = clock.today_utc()
    audit = audit_source(
        _path(arguments.get("path", "."), request.workspace),
        today=today,
        to=arguments.get("to"),
    )
    everything = arguments.get("all", False)
    return _tool_result(
        _bounded_audit(audit, everything=everything),
        standard=request.standard,
        summary=reporting.format_audit_source(audit, today=today).splitlines()[0],
    )


def _tool_validate_config(
    request: _Request, arguments: dict[str, Any]
) -> dict[str, Any]:
    from . import catalog, doctor

    config = _readonly_config(_path(arguments["config"], request.workspace))
    models = catalog.resolve_models(config)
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
        standard=request.standard,
        brief=f"Config is not valid: {len(checks)} refused; see checks."
        if checks
        else "Config is valid.",
    )


def _tool_dry_run_plan(request: _Request, arguments: dict[str, Any]) -> dict[str, Any]:
    from . import plan as planning
    from .config import require_prompt_selection

    config = _readonly_config(_path(arguments["config"], request.workspace))
    require_prompt_selection(config, config.get("profiles"))
    today = clock.today_utc()
    plan = planning.dry_run_plan(config, today=today, pricing_evidence=True)
    output = planning.dry_run_output(plan, today)
    return _tool_result(
        {"ok": not plan["budget_limits"]["violations"], **output},
        standard=request.standard,
        brief=_plan_line(output),
    )


def _tool_migrate_plan(request: _Request, arguments: dict[str, Any]) -> dict[str, Any]:
    from . import migrate

    config_path = _path(arguments["config"], request.workspace)
    _readonly_config(config_path)
    today = clock.today_utc()
    report = migrate.build_report(config_path, today, source=request.workspace)
    _cap_migrate_calls(report)
    return _tool_result(
        report,
        standard=request.standard,
        summary=migrate.format_report(report, today=today).splitlines()[0],
    )


def _tool_draft_contract(
    request: _Request, arguments: dict[str, Any]
) -> dict[str, Any]:
    from . import contract_draft

    responses = arguments.get("responses")
    report = contract_draft.build_report(
        _path(arguments["path"], request.workspace),
        arguments.get("target"),
        _path(responses, request.workspace) if responses is not None else None,
    )
    report["next_commands"] = []
    safe = _redact_text_only(report)
    if leaked := _first_difference(report["config"], safe["config"]):
        return _tool_error(
            f"the draft holds a value that looks like a secret at {leaked}; "
            "no draft is returned. Run the CLI draft-contract on the workspace instead",
            request.standard,
        )
    return _tool_result(
        safe,
        standard=request.standard,
        summary=contract_draft.format_report(report).splitlines()[1],
        redact_keys=False,
    )


def _tool_diff_baseline(request: _Request, arguments: dict[str, Any]) -> dict[str, Any]:
    from . import compare as comparison

    baseline = comparison.load_saved_result(
        _path(arguments["baseline"], request.workspace), "baseline"
    )
    current = comparison.load_saved_result(
        _path(arguments["current"], request.workspace), "current"
    )
    report = comparison.compare_results(baseline, current)
    if not report["ok"]:
        brief = "not ok; see models and warnings."
    elif report["warnings"]:
        brief = "ok, with warnings; see warnings."
    else:
        brief = "ok."
    return _tool_result(report, standard=request.standard, brief=f"Comparison: {brief}")


def _tool_verify(request: _Request, arguments: dict[str, Any]) -> dict[str, Any]:
    from . import attestation, reporting

    record_path = _path(arguments["record"], request.workspace)
    report = attestation.verify_record(
        attestation.load_record(record_path),
        record_path,
        clock.today_utc(),
        arguments.get("max_age_days", attestation.DEFAULT_MAX_AGE_DAYS),
        root=request.workspace,
    )
    summary = reporting.format_verify(report).splitlines()[0]
    return _tool_result(report, standard=request.standard, summary=summary)


def _tool_gate(request: _Request, arguments: dict[str, Any]) -> dict[str, Any]:
    from . import attestation, reporting

    workspace = request.workspace
    selection = _gate_selection(arguments)
    report = attestation.gate(
        _path(arguments.get("config", "benchmark.json"), workspace),
        [_path(item, workspace) for item in arguments["records"]],
        clock.today_utc(),
        arguments.get("max_age_days", attestation.DEFAULT_MAX_AGE_DAYS),
        selection=selection,
        root=workspace,
        repository=arguments.get("repository"),
        environ=os.environ,
    )
    summary = reporting.format_gate(report).splitlines()[0]
    return _tool_result(report, standard=request.standard, summary=summary)


def _tool_run_preflight(request: _Request, arguments: dict[str, Any]) -> dict[str, Any]:
    from . import plan as planning
    from . import runner

    config_path = _path(arguments["config"], request.workspace)
    config = _config(config_path, run=True)
    # A mock row with this adapter gets a real client, which sends.
    if config.get("discovery") or any(
        model.get("provider") != "mock" or model.get("adapter") == "openai_responses"
        for model in config.get("models", [])
    ):
        return _paid_run(request, arguments, config)
    planning.check_budget(config)
    result = runner.run_benchmark(config)
    return _tool_result(result, standard=request.standard, brief=_run_line(result))


_TOOLS: dict[str, Callable[[_Request, dict[str, Any]], dict[str, Any]]] = {
    "audit_source": _tool_audit_source,
    "validate_config": _tool_validate_config,
    "dry_run_plan": _tool_dry_run_plan,
    "migrate_plan": _tool_migrate_plan,
    "draft_contract": _tool_draft_contract,
    "diff_baseline": _tool_diff_baseline,
    "verify": _tool_verify,
    "gate": _tool_gate,
    "run_preflight": _tool_run_preflight,
}


def _call(
    name: str,
    arguments: dict[str, Any],
    workspace: Path,
    params: dict[str, Any],
    *,
    standard: bool,
) -> dict[str, Any]:
    """Run the tool `name` with arguments `_arguments` accepted."""
    return _TOOLS[name](_Request(params, workspace, standard), arguments)


def _server_description() -> dict[str, Any]:
    """What `initialize` and `server/discover` both say about the server."""
    return {
        "capabilities": {"tools": {}, "resources": {}},
        "serverInfo": {"name": "llm-preflight", "version": __version__},
        "instructions": _INSTRUCTIONS,
    }


def _method_initialize(request: _Request) -> dict[str, Any]:
    return {"protocolVersion": STANDARD_PROTOCOL_VERSION, **_server_description()}


def _method_ping(request: _Request) -> dict[str, Any]:
    return {}


def _method_discover(request: _Request) -> dict[str, Any]:
    return {
        "resultType": "complete",
        "supportedVersions": [PROTOCOL_VERSION],
        **_server_description(),
    }


def _method_tools_list(request: _Request) -> dict[str, Any]:
    return {"tools": mcp_schema.tools()}


def _method_resources_list(request: _Request) -> dict[str, Any]:
    return {"resources": _resources()}


def _method_resources_read(request: _Request) -> dict[str, Any]:
    if request.params.get("uri") != SAFE_WORKFLOW_URI:
        raise ProtocolError(-32602, "unknown resource URI")
    return {
        "contents": [
            {
                "uri": SAFE_WORKFLOW_URI,
                "mimeType": "text/markdown",
                "text": SAFE_WORKFLOW,
            }
        ]
    }


def _method_tools_call(request: _Request) -> dict[str, Any]:
    params, workspace = request.params, request.workspace
    standard = request.standard
    name = str(params.get("name", ""))
    try:
        arguments = _arguments(name, params.get("arguments", {}))
        from . import model_data

        with model_data.applied(_workspace_overlay(name, workspace)):
            return _call(name, arguments, workspace, params, standard=standard)
    except ProtocolError:
        raise
    except Exception as exc:  # noqa: BLE001 - MCP tools must return errors
        return _tool_error(_error_text(exc, workspace), standard)


_METHODS: dict[str, Callable[[_Request], dict[str, Any]]] = {
    "initialize": _method_initialize,
    "ping": _method_ping,
    "server/discover": _method_discover,
    "tools/list": _method_tools_list,
    "resources/list": _method_resources_list,
    "resources/read": _method_resources_read,
    "tools/call": _method_tools_call,
}
# The methods whose 2026-07-28 result says how long a client may keep it.
_CACHEABLE_METHODS = frozenset(
    {"server/discover", "tools/list", "resources/list", "resources/read"}
)


def _error_reply(
    request_id: Any, code: int, message: str, data: dict[str, Any] | None = None
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _response(message: dict[str, Any], workspace: Path) -> dict[str, Any] | None:
    if "id" not in message:
        return None
    request_id = message["id"]
    method = message.get("method")
    if not isinstance(method, str):
        return _error_reply(request_id, -32600, "method must be a string")
    try:
        params = message.get("params", {})
        if not isinstance(params, dict):
            raise TypeError("params must be an object")
        era_metadata = params.get("_meta")
        standard = not (
            isinstance(era_metadata, dict)
            and "io.modelcontextprotocol/protocolVersion" in era_metadata
        )
        if not standard and method != "initialize":
            _meta(params)
        handler = _METHODS.get(method)
        if handler is None:
            return _error_reply(request_id, -32601, "method not found")
        result = handler(_Request(params, workspace, standard))
        if not standard and method in _CACHEABLE_METHODS:
            result.update(resultType="complete", ttlMs=0, cacheScope="private")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    except ProtocolError as exc:
        return _error_reply(
            request_id, exc.code, _relative_text(str(exc), workspace), exc.data
        )
    except Exception as exc:  # noqa: BLE001 - a request must not kill stdio
        return _error_reply(
            request_id, -32602, redact_secrets(_relative_text(str(exc), workspace))
        )


def _print_error(code: int, message: str) -> None:
    reply = _error_reply(None, code, redact_secrets(message))
    print(json.dumps(reply), flush=True)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # The message repeats arguments, so a key pasted as one is masked.
        super().error(str(redact_secrets(message)))


def main(argv: list[str] | None = None, prog: str | None = None) -> None:
    parser = _Parser(prog=prog, description="Local LLM Preflight MCP server")
    parser.add_argument("--workspace", type=Path, required=True)
    for flag, metavar in (("--allow-host", "HOST"), ("--allow-key-env", "NAME")):
        parser.add_argument(
            flag,
            action="append",
            default=[],
            metavar=metavar,
            help=f"let a live run use this {metavar.lower()} too (repeatable)",
        )
    args = parser.parse_args(argv)
    _ALLOWED.clear()
    _ALLOWED.update(f"--allow-host {host.lower()}" for host in args.allow_host)
    _ALLOWED.update(f"--allow-key-env {name}" for name in args.allow_key_env)
    workspace = args.workspace.resolve()
    if not workspace.is_dir():
        parser.error("--workspace must be a directory")
    # Read bytes, so a line that is not UTF-8 fails here and not the server.
    for raw in getattr(sys.stdin, "buffer", sys.stdin):
        try:
            message = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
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
        if _EXIT_AFTER_REPLY:
            raise SystemExit(_EXIT_AFTER_REPLY.pop())


if __name__ == "__main__":
    main()
