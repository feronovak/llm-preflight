from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shlex
import subprocess  # nosec B404 - only CalledProcessError is used
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NoReturn

from . import (
    __version__,
    canary,
    capability_ledger,
    catalog_probe,
    contract_draft,
    env,
    features,
    model_data,
    retirement_pr,
    runner,
)
from . import catalog as model_catalog
from . import retirements as retirement_data
from .approval import (
    create_approval_receipt,
    create_standing_approval,
    load_approval_receipt,
    reserve_and_write,
    standing_approval_plan_date,
    verify_approval_receipt,
    verify_standing_approval,
    write_approval_receipt,
    write_json_artifact,
)
from .attestation import (
    DEFAULT_MAX_AGE_DAYS,
    DEFAULT_SELECTION,
    attest_result,
    current_fingerprints,
    default_record_path,
    describe_route,
    gate,
    load_record,
    printable,
    verify_record,
)
from .call_sites import (
    Call,
    leaving_target_lines,
    named_models,
    old_data_line,
    overlay_line,
    text_lines,
)
from .capability_ledger import load_ledger
from .catalog import (
    classify_catalog_model,
    model_label,
    model_name_suffix,
)
from .catalog_watch import (
    build_candidate_config,
    catalog_diff,
    default_snapshot_path,
    load_snapshot,
    save_snapshot,
    snapshot_catalog,
)
from .change_plan import git_change_plan, unreadable_note
from .client import PROVIDER_DEFAULTS
from .contracts import (
    check_contract,
    contract_fixtures_declared,
    selection_fingerprint,
    without_prompt_files,
)
from .eligibility import eligibility_next_step, smoke_eligibility_report
from .env import resolve_config_env_file
from .features import (
    _matching_source_model,
    _priced_by_overlay,
    apply_environment,
    apply_migration_check,
    apply_model_aliases,
    apply_provider_presets,
    apply_smoke_mode,
    budget_limits,
    check_budget,
    doctor_report,
    estimate_budget,
    filter_changed_models,
    is_network_path,
    load_json,
    load_replay_source,
    load_saved_result,
    load_source_config,
    matrix_report,
    replay_config,
    restored_base_url,
)
from .git import run_git
from .interactive import InteractiveServices, select_interactively
from .migrate import build_report as build_migrate_report
from .migrate import exit_code as migrate_exit_code
from .migrate import exit_decision as migrate_exit_decision
from .migrate import format_report as format_migrate_report
from .migrate import models_data_flag
from .presets import preset_warnings
from .pricing import (
    annotate_coverage,
    owner_price_warnings,
    pricing_check_passes,
    pricing_coverage_report,
    pricing_freshness_report,
    resolve_pricing,
)
from .private_files import require_fcntl, write_private_text
from .profiles import BUILTIN_PROFILES
from .providers import bedrock_region
from .redaction import (
    mask_base_url,
    mask_base_urls,
    redact_secrets,
    without_credentials,
)
from .reporting import render_card_svg, render_job_summary, render_report_html
from .retirements import (
    DEFAULT_MAX_AGE_DAYS as ROW_MAX_AGE_DAYS,
)
from .retirements import (
    chain_text,
    ci_decision,
    cleared_retirement,
    expiry_notice,
    is_stale_warning,
    output_fields,
    retirement_report,
    retirement_verdict,
    selected_snapshot,
    unique_next_commands,
)
from .runner import (
    STOP_ON_MODES,
    benchmark_run_lock,
    canonical_test_selector,
    load_config,
    model_failed,
    profile_request_breakdown,
    profile_selector_text,
    require_prompt_selection,
    result_failed,
    run_counts,
    select_custom_prompt,
    select_test_profiles,
    selected_profiles,
    validate_config_shape,
    validate_config_validations,
    validate_prompt_type,
)
from .security import require_https_for_credentials
from .source_audit import scan_source

_ENV_TEMPLATE = """# Copy this file to .env.production beside your benchmark configuration.
# For an existing .env.production, add only missing lines; preserve populated keys.
# Fill only the providers you use. Never commit .env.production or share API keys.
# Key-management pages may require sign-in and API billing activation.

# OpenAI / GPT: https://platform.openai.com/api-keys
OPENAI_API_KEY=""

# Anthropic / Claude: https://platform.claude.com/settings/keys
ANTHROPIC_API_KEY=""

# Google Gemini via AI Studio: https://aistudio.google.com/api-keys
GEMINI_API_KEY=""

# xAI / Grok: sign in and open API keys at https://console.x.ai/
XAI_API_KEY=""

# DeepSeek: https://platform.deepseek.com/api_keys
DEEPSEEK_API_KEY=""

# Alibaba Model Studio / Qwen: use a Singapore key for the default international route.
# https://modelstudio.console.alibabacloud.com/ap-southeast-1/settings/api-key
DASHSCOPE_API_KEY=""

# Z.ai / GLM: use a key with standard API access, not only Coding Plan access.
# https://z.ai/manage-apikey/apikey-list
ZAI_API_KEY=""

# Moonshot / Kimi international API key, separate from Kimi Code subscription keys.
# https://platform.kimi.ai/console/api-keys
MOONSHOT_API_KEY=""

# MiniMax: create a pay-as-you-go API key for the standard native API route.
# https://platform.minimax.io/console/access
MINIMAX_API_KEY=""

# Mistral: create a Studio API key, not a Vibe key.
# https://console.mistral.ai/api-keys
MISTRAL_API_KEY=""

# Meta / Muse: dev.meta.ai dashboard, API keys tab; keys start with LLM_.
MODEL_API_KEY=""

# Cohere / Command: https://dashboard.cohere.com/api-keys
COHERE_API_KEY=""

# OpenRouter: routed models use this key, separately from native provider keys.
# https://openrouter.ai/settings/keys
OPENROUTER_API_KEY=""

# TypeSafe / Jev: optional catalog access; excluded from the text live run.
# Sign in and open API keys at https://console.typesafe.ai/
TYPESAFE_API_KEY=""

# Microsoft Foundry resource key, sent as a Bearer token; set base_url in the config, not here.
FOUNDRY_API_KEY=""

# Amazon Bedrock API key, sent as a Bearer token; set base_url in the config, not here.
AWS_BEARER_TOKEN_BEDROCK=""
"""

INSTRUCTION_BLOCK_START = "<!-- llm-preflight:agent-instructions:v1:start -->"
INSTRUCTION_BLOCK_END = "<!-- llm-preflight:agent-instructions:v1:end -->"
_INSTRUCTION_BLOCK = """<!-- llm-preflight:agent-instructions:v1:start -->
## LLM preflight operating rules

Before changing a model ID, provider call, prompt, parser, or tool definition:

1. Read the benchmark configuration and preserve the deployed contract unless a
   contract change is explicitly approved.
2. Run `--doctor`, `--pricing-check`, and `--dry-run` before any live benchmark.
   When the config declares response fixtures or tools, also run
   `--contract-check` without provider access.
   Report the dry-run `retirements` decision with the plan.
   Report `models_data` and any `bundled_status` from the `--json` output.
3. Treat a validator failure as evidence, not a reason to weaken the validator.
   Inspect a saved response or make an explicitly approved contract change.
4. Do not infer a provider for an unknown model ID; use `provider:model`.
5. Do not approve a model, raise a spend limit, or start paid work without
   explicit user approval.
6. Surface every `blocking_warnings` entry verbatim, then run
   `llm-preflight CONFIG --doctor --json` before paid work or approval.

This block is managed by `llm-preflight init --agent-instructions PATH`.
<!-- llm-preflight:agent-instructions:v1:end -->"""


def _render_instruction_block(current: str) -> str:
    starts = current.count(INSTRUCTION_BLOCK_START)
    ends = current.count(INSTRUCTION_BLOCK_END)
    if starts == 0 and ends == 0:
        separator = "" if not current or current.endswith("\n") else "\n"
        return f"{current}{separator}{_INSTRUCTION_BLOCK}\n"
    if starts != 1 or ends != 1:
        raise ValueError("instruction file has incomplete or duplicate managed markers")
    start = current.index(INSTRUCTION_BLOCK_START)
    end = current.index(INSTRUCTION_BLOCK_END)
    if end < start:
        raise ValueError("instruction file has managed markers in the wrong order")
    end += len(INSTRUCTION_BLOCK_END)
    return f"{current[:start]}{_INSTRUCTION_BLOCK}{current[end:]}"


def _prepare_instruction_block(path: Path) -> tuple[str, str]:
    if path.exists() and path.is_dir():
        raise ValueError(
            "agent instruction destination must be a file, not a directory"
        )
    if path.is_symlink():
        raise ValueError(
            "agent instruction destination is a symbolic link; refusing to replace it"
        )
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    return current, _render_instruction_block(current)


def _write_instruction_block(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent, text=True
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def catalog_output(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return catalog entries safe for terminal/CI output."""
    return redact_secrets(
        [
            {key: value for key, value in model.items() if key != "headers"}
            for model in models
        ]
    )


def format_progress_event(event: dict[str, Any], color: bool = False) -> str:
    if event["type"] == "model_start":
        return (
            f"{_style('Model', '1;36', color)} "
            f"{event['model_index']}/{event['model_total']}: "
            f"{event['provider']} — {event['model']} "
            f"({event['request_total']} requests)"
        )
    if event["type"] == "request_complete":
        if event["status"] != "ok":
            status_text = "API FAIL"
            if event.get("error"):
                status_text += f" ({event['error']})"
            status_color = "31"
        elif event.get("valid_output") is False:
            status_text = "API OK / TEST FAIL"
            if event.get("evaluation_error"):
                status_text += f" ({event['evaluation_error']})"
            status_color = "33"
        elif event.get("valid_output") is True:
            status_text = "API OK / TEST OK"
            status_color = "32"
        else:
            status_text = "API OK"
            status_color = "32"
        status = _style(status_text, status_color, color)
        input_tokens = event.get("input_tokens")
        output_tokens = event.get("output_tokens")
        tokens = (
            f"{input_tokens}/{output_tokens}"
            if input_tokens is not None and output_tokens is not None
            else "n/a"
        )
        cost = event.get("estimated_cost_usd")
        return (
            f"  Request {event['request_index']}/{event['request_total']} "
            f"[{event['phase']}]: {status} | tokens in/out {tokens} | "
            f"cost {'n/a' if cost is None else f'${cost:.6f}'}"
            + (
                f" | preview {event['response_preview']}"
                if event.get("response_preview")
                else ""
            )
        )
    if event["type"] == "model_complete":
        cost = event.get("estimated_cost_usd")
        invalid_outputs = int(event.get("invalid_outputs", 0))
        done_color = "1;32" if event["failed"] == 0 and invalid_outputs == 0 else "1;33"
        done = _style("Done:", done_color, color)
        return (
            f"  {done} {event['successful']}/{event['requests']} API ok, "
            f"{event['failed']} request errors, {invalid_outputs} invalid outputs | "
            f"tokens in/out "
            f"{event['input_tokens']}/{event['output_tokens']} | "
            f"cost {'n/a' if cost is None else f'${cost:.6f}'}"
        )
    raise ValueError(f"unknown progress event {event['type']!r}")


def _selected_numbers(value: str, count: int) -> list[int]:
    indexes = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        if not item.isdigit() or not 1 <= int(item) <= count:
            raise ValueError(
                f"invalid selection {item!r}; choose numbers from 1 to {count}"
            )
        indexes.append(int(item) - 1)
    return indexes


def _models_from_cli(value: str) -> list[dict[str, Any]]:
    models = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        provider, separator, model = item.partition(":")
        if not separator and not provider.startswith(("gpt-", "o1", "o3", "o4")):
            raise ValueError(
                "unprefixed model names must be OpenAI model IDs; use provider:model"
            )
        models.append(
            {"provider": provider, "model": model}
            if separator
            else {"provider": "openai", "model": provider}
        )
    if not models:
        raise ValueError("--models must name at least one model")
    return models


@contextmanager
def _check_result_dir_lock(output_dir: Path) -> Iterator[None]:
    """Refuse a held run lock without creating any file (a --no-save run)."""
    fcntl = require_fcntl()

    try:
        descriptor = os.open(output_dir / ".llm-preflight.run.lock", os.O_WRONLY)
    except OSError:
        yield  # no lock file, so no other run holds this directory
        return
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(
                f"a benchmark is already running for {output_dir}; wait for it to finish"
            ) from exc
        yield
    finally:
        os.close(descriptor)


def _result_dir_lock(output_dir: Path, *, enabled: bool) -> Any:
    """Lock the result directory; a --no-save run only checks it, creating nothing."""
    if enabled:
        return benchmark_run_lock(output_dir)
    return _check_result_dir_lock(output_dir)


def _check_quick_providers(models: list[dict[str, Any]]) -> None:
    known = sorted({*PROVIDER_DEFAULTS, "openai_compatible"})
    for model in models:
        if model["provider"] not in known:
            raise ValueError(
                f"unsupported provider {model['provider']!r}; choose {', '.join(known)}"
            )


_RETIREMENT_EXIT = {"fail": 1, "inconclusive": 3}


_STALE_NOTE = "a stale snapshot row on an active model is a warning"
_STALE_WARNING = f"{_STALE_NOTE}; add --require-fresh-data to exit 3"


def _retirement_exit(decision: str, ci: bool) -> None:
    if ci and decision in _RETIREMENT_EXIT:
        raise SystemExit(_RETIREMENT_EXIT[decision])


def _checked_retirement_exit(
    decision: str, verdicts: list[dict[str, Any]], args: argparse.Namespace
) -> None:
    """The `--ci` exit of `--doctor` and `--dry-run`, saying why a stale row passed."""
    exits_on = ci_decision(decision, verdicts, args.require_fresh_data)
    if args.ci and exits_on != decision:
        print(f"Warning: {_STALE_WARNING}.", file=sys.stderr)
    _retirement_exit(exits_on, args.ci)


def _old_row_note(verdict: dict[str, Any]) -> str:
    """`retiring` does not say that its row is old, so text adds it."""
    age = verdict.get("data_age_days") or 0
    if verdict["status"] != "retiring" or age <= ROW_MAX_AGE_DAYS:
        return ""
    return (
        f"; snapshot row reviewed {verdict['as_of']} is older than "
        f"{ROW_MAX_AGE_DAYS} days"
    )


def _retirement_phrase(verdict: dict[str, Any]) -> str:
    status = verdict["status"]
    if status in {"retired", "retiring"}:
        when = verdict.get("retirement_date", "(date not recorded)")
        replacement = verdict.get("replacement")
        chain = chain_text(verdict.get("replacement_chain"))
        tail = (
            f"replacement {chain or replacement}"
            if replacement
            else "no single replacement recorded"
        )
        alias = (
            f" (alias of {verdict['matched_id']})" if "matched_id" in verdict else ""
        )
        return f"{status} {when}, {tail}{alias}{_old_row_note(verdict)}"
    if status == "alias_unmapped":
        return f"alias_unmapped (candidates: {', '.join(verdict['alias_candidates'])})"
    if status == "stale":
        return f"snapshot stale ({verdict['reason']})"
    return status


def _retirement_brief(entry: dict[str, Any]) -> str:
    when = entry.get("retirement_date")
    brief = f"{entry['status']} {when}" if when else entry["status"]
    return brief + _old_row_note(entry)


def _next_block(payload: dict[str, Any], entries: list[dict[str, Any]]) -> list[str]:
    """Commands plus one line per model that retires without a replacement."""
    commands = payload.get("next_commands", [])
    missing = list(
        dict.fromkeys(
            (entry["model"], entry["retirement"]["source_url"])
            for entry in entries
            if entry["retirement"]["status"] in {"retired", "retiring"}
            and "replacement" not in entry["retirement"]
        )
    )
    chains = list(
        dict.fromkeys(
            f"  {entry['model']}: replacement {text}"
            for entry in entries
            if entry["retirement"]["status"] in {"retired", "retiring"}
            and (text := chain_text(entry["retirement"].get("replacement_chain")))
        )
    )
    if not commands and not missing:
        return []
    lines = ["Next:"]
    lines.extend(f"  {command}" for command in commands)
    lines.extend(
        f"  {model}: no single replacement recorded; see {url}"
        for model, url in missing
    )
    lines.extend(chains)
    return lines


_AUDIT_MODEL_LIMIT = 10
_AUDIT_LOCATION_LIMIT = 3
_AUDIT_FILE_SELECTION = {
    "git": "Files: tracked by git, plus untracked files .gitignore does not exclude.",
    "filesystem": (
        "Files: every file under the path; .gitignore is not applied because {reason}."
    ),
    "file": "Files: the named file.",
}
_AUDIT_NOTHING_READ = {
    "git": "git lists no tracked or unignored source file under the path",
    "filesystem": "the path holds no source file outside skipped directories",
}
_AUDIT_NOTHING_UTF8 = "no selected source file could be read as UTF-8 text"
_AUDIT_CI_EXIT = {
    0: "no referenced model has a retirement finding in the snapshot",
    1: "a referenced model is retired",
    3: "a referenced model is retiring or its snapshot row is stale",
}
_AUDIT_CI_NOTHING_READ = "no file was audited, so nothing is verified."


def _counted(count: int, noun: str, plural: str | None = None) -> str:
    return f"{count} {noun if count == 1 else plural or noun + 's'}"


def _audit_ci_reason(
    code: int,
    unknown_ids: int,
    unmapped_ids: int,
    retiring_refs: int,
    runtime_built: int,
    unreadable: int = 0,
) -> str:
    notes = []
    base = _AUDIT_CI_EXIT[code]
    if code == 3 and (unmapped_ids or unreadable) and not retiring_refs:
        base = ""
    if code == 3 and unreadable:
        what = _counted(
            unreadable, "selected file or folder", "selected files or folders"
        )
        notes.append(f"{what} could not be read")
    if code == 3 and unmapped_ids:
        notes.append(
            f"{_counted(unmapped_ids, 'alias', 'aliases')} could not be mapped "
            "to a snapshot row"
        )
    notes.extend(_unverified_notes(unknown_ids, runtime_built))
    return "; ".join([part for part in [base, *notes] if part]) + "."


def _unverified_notes(unknown_ids: int, runtime_built: int) -> list[str]:
    """What an audit could not check, for the exit line."""
    notes = []
    if unknown_ids:
        notes.append(
            f"{_counted(unknown_ids, 'reference')} "
            f"{'has' if unknown_ids == 1 else 'have'} no snapshot row and "
            f"{'is' if unknown_ids == 1 else 'are'} not verified"
        )
    if runtime_built:
        notes.append(
            f"{_counted(runtime_built, 'runtime-built reference')} "
            f"{'is' if runtime_built == 1 else 'are'} not verified"
        )
    return notes


def _audit_exit_line(
    decision: str,
    ci: bool,
    audited: bool = True,
    unknown_ids: int = 0,
    unmapped_ids: int = 0,
    retiring_refs: int = 0,
    runtime_built: int = 0,
    exits_on: str | None = None,
    unreadable: int = 0,
) -> str:
    """`exits_on` is the decision `--ci` exits on when stale rows only warn."""
    code = _RETIREMENT_EXIT.get(exits_on or decision, 0)
    if exits_on and exits_on != decision:
        notes = [_STALE_WARNING, *_unverified_notes(unknown_ids, runtime_built)]
        flag = "(--ci)" if ci else "— --ci also exits 0 on this decision"
        return f"Exit 0 {flag}: {'; '.join(notes)}."
    if ci:
        reason = (
            _audit_ci_reason(
                code,
                unknown_ids,
                unmapped_ids,
                retiring_refs,
                runtime_built,
                unreadable,
            )
            if audited
            else _AUDIT_CI_NOTHING_READ
        )
        return f"Exit {code} (--ci): {reason}"
    if code:
        return f"Exit 0 — add --ci to exit {code} on this decision."
    return "Exit 0 — --ci also exits 0 on this decision."


def _audit_groups(references: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """References grouped by model ID, most-referenced first, then first seen."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in references:
        groups.setdefault(item["model"], []).append(item)
    return sorted(groups.values(), key=len, reverse=True)


def _audit_group_lines(
    group: list[dict[str, Any]], show_all: bool, with_next: bool
) -> list[str]:
    verdict = group[0]["retirement"]
    lines = [
        (
            f"  {group[0]['model']} ({_counted(len(group), 'reference')}) — "
            f"{_retirement_phrase(verdict)}"
        )
    ]
    shown = group if show_all else group[:_AUDIT_LOCATION_LIMIT]
    lines.extend(f"    {item['path']}:{item['line']}" for item in shown)
    if len(group) > len(shown):
        lines.append(
            f"    {_counted(len(group) - len(shown), 'more location')} — use --all"
        )
    if with_next:
        lines.append(f"    Next: {verdict.get('next_command', verdict['next_step'])}")
    return lines


def _audit_coverage_line(coverage: dict[str, int]) -> str:
    return (
        f"Coverage: {_counted(coverage['found'], 'model reference')} found, "
        f"{coverage['unknown']} unknown, {coverage['runtime_built']} runtime-built, "
        f"{coverage['skipped']} skipped."
    )


def _audit_unknown_lines(references: list[dict[str, Any]], show_all: bool) -> list[str]:
    """The references the Decision line counts as unknown."""
    unknown = [i for i in references if i["retirement"]["status"] == "unknown"]
    if not unknown:
        return []
    named = [item for item in unknown if item["model"]]
    nameless = [item for item in unknown if not item["model"]]
    unpriced = sum(item["status"] == "pricing_unknown" for item in unknown)
    head = f"Unknown (no data): {_counted(len(unknown), 'reference')}"
    if unpriced:
        head += f", {unpriced} also without a bundled price"
    if not show_all:
        return [f"{head} — use --all to list them."]
    lines = [f"{head}:"]
    for group in _audit_groups(named):
        lines.extend(_audit_group_lines(group, show_all, with_next=False))
    if nameless:
        lines.append(f"  name not shown ({_counted(len(nameless), 'reference')})")
        lines.extend(f"    {item['path']}:{item['line']}" for item in nameless)
    return lines


def _audit_unresolved_lines(unresolved: list[dict[str, Any]]) -> list[str]:
    lines = []
    for heading, kind in (("Runtime-built:", "runtime_built"), ("Skipped:", "skipped")):
        places = [item for item in unresolved if item["kind"] == kind]
        if places:
            lines.append(heading)
            lines.extend(f"    {item['path']}:{item['line']}" for item in places)
    return lines


def _audit_verdicts(audit: dict[str, Any]) -> list[dict[str, Any]]:
    return [item["retirement"] for item in audit["references"]]


def _calls_line(summary: dict[str, int]) -> str:
    breaking, review = summary["still_breaks"], summary["needs_review"]
    line = (
        f"Calls: {summary['found']} found; "
        f"{breaking} still {_verb(breaking, 'break')}, "
        f"{review} {_verb(review, 'need')} review, "
        f"{summary['swap_only']} {_verb(summary['swap_only'], 'need')} only the new ID"
    )
    if summary["ok"]:
        line += f", {summary['ok']} unchanged"
    if summary["files_not_parsed"]:
        files = _counted(summary["files_not_parsed"], "Python file")
        line += f"; {files} not parsed, so not checked"
    return f"{line}."


def _verb(count: int, verb: str) -> str:
    return f"{verb}s" if count == 1 else verb


def _audit_call_lines(
    audit: dict[str, Any], show_all: bool, calls: list[Call] | None
) -> list[str]:
    summary = audit["call_summary"]
    if not summary["found"] and not summary["files_not_parsed"]:
        return []
    lines = [_calls_line(summary)]
    named = named_models(audit["references"], retirement_data.today_utc())
    if note := overlay_line(
        audit["call_sites"], named, retirement_data.today_utc(), calls
    ):
        lines.append(note)
    sites = audit["call_sites"]
    if note := old_data_line(sites):
        lines.append(note)
    lines.extend(leaving_target_lines(sites))
    if not show_all:  # what breaks first, then what a rule found may break
        sites = sorted(
            (site for site in sites if site["findings"]),
            key=lambda site: site["result"] != "still_breaks",
        )
    shown = sites if show_all else sites[:_AUDIT_MODEL_LIMIT]
    if shown:
        lines.append("Call sites:" if show_all else "Calls with findings:")
    for site in shown:
        lines.extend(text_lines(site))
    hidden = audit["call_summary"]["found"] - len(shown)
    if hidden and not show_all:
        lines.append(f"{_counted(hidden, 'more call')} — use --all")
    return lines


def _call_site_exit_line(
    summary: dict[str, int], decision_line: str, decision_code: int, stale: bool
) -> str:
    """The one exit line under `--fail-on-call-sites`: its code and every cause."""
    breaking, review = summary["still_breaks"], summary["needs_review"]
    reviewed = (
        f"; {_counted(review, 'call')} {_verb(review, 'need')} review" if review else ""
    )
    if not breaking:
        return f"{decision_line.removesuffix('.')}{reviewed}."
    broken = f"{_counted(breaking, 'call')} still {_verb(breaking, 'break')}"
    if not decision_code:
        # A breaking call outranks a stale row, so no flag changes this exit.
        warned = f"; {_STALE_NOTE}" if stale else ""
        return f"Exit 1 (--fail-on-call-sites): {broken}{reviewed}{warned}."
    reason = decision_line.partition(": ")[2].removesuffix(".")
    return f"Exit 1 (--ci): {reason}; {broken} (--fail-on-call-sites){reviewed}."


def _audit_exits_on(audit: dict[str, Any], require_fresh: bool) -> str:
    """The decision `--ci` exits on: stale rows only warn when all files were read."""
    if audit["files_unreadable"]:
        return str(audit["decision"])
    return ci_decision(audit["decision"], _audit_verdicts(audit), require_fresh)


def _audit_exit_code(
    audit: dict[str, Any], fail_on_call_sites: bool, require_fresh: bool = False
) -> int:
    """The `--ci` exit code: a breaking call outranks the retirement decision."""
    if fail_on_call_sites and audit["call_summary"]["still_breaks"]:
        return 1
    exits_on = _audit_exits_on(audit, require_fresh)
    return _RETIREMENT_EXIT.get(exits_on, 0)


def _format_audit_source(
    audit: dict[str, Any],
    show_all: bool = False,
    ci: bool = False,
    require_fresh: bool = False,
    fail_on_call_sites: bool = False,
    calls: list[Call] | None = None,
) -> str:
    """`calls` are what the audit's `call_sites` were judged from."""
    files_lines = [
        _AUDIT_FILE_SELECTION[audit["file_selection"]].format(
            reason=audit["file_selection_reason"]
        )
    ]
    unreadable = audit["files_unreadable"]
    if unreadable:
        files_lines.append(
            f"Not audited: {_counted(unreadable, 'file or folder', 'files or folders')} "
            "that could not be opened or read as UTF-8 text."
        )
    if not audit["files_scanned"]:
        why = (
            _AUDIT_NOTHING_UTF8
            if unreadable
            else _AUDIT_NOTHING_READ[audit["file_selection"]]
        )
        lines = [
            f"Decision: inconclusive — nothing was audited: {why}.",
            _audit_exit_line(audit["decision"], ci, audited=False),
            *files_lines,
        ]
        return "\n".join(lines) + "\n"
    references = audit["references"]
    statuses = [item["retirement"]["status"] for item in references]
    retired = statuses.count("retired")
    retiring = statuses.count("retiring") + statuses.count("stale")
    unknown = statuses.count("unknown")
    unmapped = statuses.count("alias_unmapped")
    unmapped_ids = len(
        {
            i["model"]
            for i in references
            if i["retirement"]["status"] == "alias_unmapped"
        }
    )
    decision = (
        "none (no reference is in the retirement snapshot)"
        if audit["decision"] == "none"
        else audit["decision"]
    )
    lines = [
        (
            f"Decision: {decision} — {_counted(audit['files_scanned'], 'file')} "
            f"audited; {_counted(len(references), 'model reference')}: "
            f"{retired} retired, {retiring} retiring or stale, {unknown} unknown"
            f"{f', {unmapped} alias unmapped' if unmapped else ''}."
        ),
        _audit_exit_line(
            audit["decision"],
            ci,
            True,
            unknown,
            unmapped_ids,
            retiring
            - (
                0
                if require_fresh
                else sum(map(is_stale_warning, _audit_verdicts(audit)))
            ),
            audit["coverage"]["runtime_built"],
            _audit_exits_on(audit, require_fresh),
            unreadable,
        ),
        *files_lines,
        _audit_coverage_line(audit["coverage"]),
        *_audit_call_lines(audit, show_all, calls),
    ]
    if fail_on_call_sites:
        code = _audit_exit_code(audit, False, require_fresh)
        exits_on = _audit_exits_on(audit, require_fresh)
        lines[1] = _call_site_exit_line(
            audit["call_summary"], lines[1], code, exits_on != audit["decision"]
        )
    retired_groups = _audit_groups(
        [item for item in references if item["retirement"]["status"] == "retired"]
    )
    retiring_groups = _audit_groups(
        [
            item
            for item in references
            if item["retirement"]["status"] in {"retiring", "stale"}
        ]
    )
    limit = len(retired_groups) + len(retiring_groups)
    if not show_all:
        limit = min(limit, _AUDIT_MODEL_LIMIT)
    retired_shown = retired_groups[:limit]
    retiring_shown = retiring_groups[: limit - len(retired_shown)]
    for heading, shown in (
        ("Retired:", retired_shown),
        ("Retiring or stale:", retiring_shown),
    ):
        if shown:
            lines.append(heading)
        for group in shown:
            lines.extend(_audit_group_lines(group, show_all, with_next=True))
    unmapped_groups = _audit_groups(
        [
            item
            for item in references
            if item["retirement"]["status"] == "alias_unmapped"
        ]
    )
    if unmapped_groups:
        lines.append("Alias not mapped:")
        for group in unmapped_groups:
            lines.extend(_audit_group_lines(group, show_all, with_next=True))
    hidden_retired = len(retired_groups) - len(retired_shown)
    hidden_retiring = len(retiring_groups) - len(retiring_shown)
    if hidden_retired or hidden_retiring:
        lines.append(
            f"{_counted(hidden_retired + hidden_retiring, 'more model')} "
            f"({hidden_retired} retired, {hidden_retiring} retiring or stale) "
            "— use --all"
        )
    lines.extend(_audit_unknown_lines(references, show_all))
    unpriced = [
        item
        for item in audit["findings"]
        if item["retirement"]["status"]
        not in {"retired", "retiring", "stale", "alias_unmapped", "unknown"}
    ]
    unpriced_groups = _audit_groups(unpriced)
    if unpriced and show_all:
        lines.append("Pricing unknown, no retirement finding:")
        for group in unpriced_groups:
            lines.extend(_audit_group_lines(group, show_all, with_next=False))
    elif unpriced:
        lines.append(
            "Pricing unknown, no retirement finding: "
            f"{_counted(len(unpriced), 'reference')} to "
            f"{_counted(len(unpriced_groups), 'model ID')} — use --all to list them."
        )
    if show_all:
        lines.extend(_audit_unresolved_lines(audit["unresolved"]))
    verdicts = [item["retirement"] for item in references]
    lines.extend(
        dict.fromkeys(
            f"Overlay: {message}"
            for item in references
            if (
                message := cleared_retirement(
                    f"{item['provider']}:{item['model']}", item["retirement"]
                )
            )
        )
    )
    _append_expiry_notice(lines, selected_snapshot(verdicts), verdicts)
    return "\n".join(lines) + "\n"


def _format_doctor(report: dict[str, Any]) -> str:
    lines = [
        "Doctor: " + ("ok" if report["ok"] else "failed"),
        f"Models: {report['models']}",
    ]
    for check in report["checks"]:
        if not check["ok"]:
            status = "fail"
        elif check.get("severity") == "warning":
            status = "warning"
        else:
            status = "ok"
        model = f"{check.get('model')}: " if check.get("model") else ""
        lines.append(f"- {status}: {model}{check['message']}")
    if "retirement" in report:
        lines.extend(
            _next_block(
                report["retirement"],
                [
                    {"model": e["model"], "retirement": e}
                    for e in report["retirement"]["models"]
                    if e["status"] in {"retired", "retiring"}
                ],
            )
        )
        _append_expiry_notice(
            lines,
            report["retirement"].get("snapshot", {}),
            report["retirement"]["models"],
        )
    return "\n".join(lines) + "\n"


def _expiring_overlay(
    snapshot: dict[str, Any], verdicts: list[dict[str, Any]]
) -> str | None:
    """The overlay file's label when its row sets the snapshot's last valid day."""
    overlay = model_data.active()
    if overlay is None or not snapshot.get("valid_until"):
        return None
    valid_until = date.fromisoformat(snapshot["valid_until"])
    oldest = (valid_until - timedelta(days=ROW_MAX_AGE_DAYS)).isoformat()
    answers = any(
        verdict.get("data_source") == "overlay"
        and verdict["status"] != "retired"
        and verdict.get("as_of") == oldest
        for verdict in verdicts
    )
    return overlay.label if answers else None


def _append_expiry_notice(
    lines: list[str], snapshot: dict[str, Any], verdicts: list[dict[str, Any]]
) -> None:
    notice = expiry_notice(
        snapshot, retirement_data.today_utc(), _expiring_overlay(snapshot, verdicts)
    )
    if notice:
        lines.append(notice)


def _fixture_outcome(fixture: dict[str, str]) -> str:
    """The result of one fixture, with why it differs from the expectation."""
    outcome = f"expected {fixture['expected']}, got {fixture['actual']}"
    if "reason" in fixture:
        return f"{outcome}: {fixture['reason']}"
    if fixture["actual"] != fixture["expected"]:
        return f"{outcome}: the validator accepted the response"
    return outcome


def _format_contract_check(report: dict[str, Any]) -> str:
    lines = ["Contract check: " + ("ok" if report["ok"] else "failed")]
    for fixture in report["fixtures"]:
        status = "ok" if fixture["actual"] == fixture["expected"] else "fail"
        lines.append(
            f"- {status}: fixture {fixture['name']} {_fixture_outcome(fixture)}"
        )
    for entry in report.get("prompt_fixtures", []):
        for fixture in entry["fixtures"]:
            status = "ok" if fixture["actual"] == fixture["expected"] else "fail"
            lines.append(
                f"- {status}: prompt {entry['prompt']} fixture {fixture['name']} "
                f"{_fixture_outcome(fixture)}"
            )
    lines.extend(
        f"- note: prompt {name} declares no fixtures"
        for name in report.get("unproven_prompts", [])
    )
    for tool in report["tools"]:
        lines.append(f"- ok: tool {tool['name']} schema")
    return "\n".join(lines) + "\n"


def _prompt_selection_flag(names: list[str]) -> str:
    """The flag that lets a plan price a config with only `prompts`. `--tests`
    splits at commas, so it leaves out a name that holds one."""
    listed = [name for name in names if "," not in name]
    if len(names) == 1 or not listed:
        return f"--prompt {shlex.quote(names[0])}"
    return f"--tests {shlex.quote(','.join(listed))}"


def _change_plan_commands(
    config: dict[str, Any], config_path: Path, environment: str | None = None
) -> list[str]:
    command = f"{_display_command()} {shlex.quote(str(config_path))}"
    suffix = f" --env {shlex.quote(environment)}" if environment else ""
    suffix += models_data_flag()
    commands = [f"{command} --doctor{suffix} --json"]
    if contract_fixtures_declared(config):
        commands.append(f"{command} --contract-check{suffix} --json")
    names = [prompt["name"] for prompt in config.get("prompts", [])]
    if "prompt" not in config and not config.get("profiles") and names:
        suffix = f" {_prompt_selection_flag(names)}{suffix}"
    commands.append(f"{command} --dry-run{suffix} --json")
    return commands


def _format_diff(diff: dict[str, Any]) -> str:
    lines = [
        *(f"Warning: {warning}" for warning in diff.get("warnings", [])),
        "| Model | Status | Latency p95 Δ | Success Δ | Cost Δ | Regressions |",
        "|---|---|---:|---:|---:|---|",
    ]
    for row in diff["models"]:
        latency = row.get("latency_p95_delta_seconds")
        success = row.get("success_rate_delta")
        cost = row.get("cost_delta_usd")
        lines.append(
            f"| {row['name']} | {row['status']} | "
            f"{'n/a' if latency is None else f'{latency:.3f}s'} | "
            f"{'n/a' if success is None else f'{success:+.0%}'} | "
            f"{'n/a' if cost is None else f'${cost:+.6f}'} | "
            f"{', '.join(row['regressions']) or 'none'} |"
        )
    return "\n".join(lines) + "\n"


def _selected_test_names(
    config: dict[str, Any], profile_selector: str | None
) -> list[str]:
    if profile_selector:
        return [
            profile["name"]
            for profile in select_test_profiles(config, profile_selector)
        ]
    if config.get("prompt_name"):
        return [config["prompt_name"]]
    return ["config prompt"]


def _test_breakdown(
    config: dict[str, Any], profile_selector: str | None
) -> list[dict[str, Any]]:
    if profile_selector:
        return profile_request_breakdown(
            select_test_profiles(config, profile_selector),
            run_counts(config)[2],
        )
    repetitions = run_counts(config)[1]
    return [
        {
            "name": config.get("prompt_name", "config prompt"),
            "requests_per_model": repetitions,
            "details": f"{repetitions} repetitions",
        }
    ]


def dry_run_plan(
    config: dict[str, Any],
    profile_selector: str | None = None,
    today: date | None = None,
    *,
    pricing_evidence: bool = False,
    owner_models: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The no-spend plan shared by `--dry-run` and the MCP `dry_run_plan` tool.

    `pricing_evidence` adds the resolved pricing ledger and its fingerprint.
    The CLI leaves them out of the plan an approval receipt hashes. A receipt
    hashes the whole plan, so a change to the plan's shape makes receipts
    written for the old shape verify as `mismatch`. Never mask a value here;
    printed plans go through `dry_run_output`. `owner_models` is the owner's
    original model rows when `config["models"]` already holds resolved rows.
    """
    _require_text_model_ids(config.get("models", []))
    budget_config = _budget_config(config, profile_selector)
    budget = estimate_budget(budget_config)
    configured_profiles = budget_config.get("profiles")
    profile_selector = profile_selector or (
        profile_selector_text(configured_profiles) if configured_profiles else None
    )
    discovery_notes: list[dict[str, str]] = []
    models = model_catalog.resolve_models(config, notes=discovery_notes)
    for model in models:
        route = {
            **PROVIDER_DEFAULTS.get(model.get("provider", "openai_compatible"), {}),
            **model,
        }
        if "base_url" in route:
            require_https_for_credentials(route, route["base_url"])
    selected = {
        (model.get("provider", "openai_compatible"), model["model"]) for model in models
    }
    retirements = retirement_report(models, today or retirement_data.today_utc())
    for entry in retirements["models"]:
        replacement = entry.get("replacement")
        if replacement and (entry["provider"], replacement) in selected:
            entry["next_step"] = (
                f"provider names {replacement} as the replacement; it is already "
                f"in this plan ({entry['source_url']})"
            )
            entry.pop("next_command", None)
    retirements["next_commands"] = unique_next_commands(retirements["models"])
    plan = {
        "benchmark": config.get("name", "llm-benchmark"),
        # The receipt hashes this plan. Keep model id, base URL and mock
        # response with only credential strings masked. catalog_output is the
        # redacted form printed by --catalog; do not use it here.
        "models": [
            without_credentials(
                {key: value for key, value in model.items() if key != "headers"}
            )
            for model in models
        ],
        "tests": _selected_test_names(config, profile_selector),
        "test_breakdown": _test_breakdown(config, profile_selector),
        "requests": budget["requests"],
        "possible_requests": budget["possible_requests"],
        "retry_max_attempts": budget["retry_max_attempts"],
        "estimated_cost_usd": budget["estimated_cost_usd"],
        "maximum_estimated_cost_usd": budget["maximum_estimated_cost_usd"],
        "budget_limits": budget_limits(budget_config, budget, models),
        "pricing_warnings": [
            *pricing_freshness_report(
                models,
                today,
                enforce_override_freshness=bool(config.get("require_current_pricing")),
            )["warnings"],
            *owner_price_warnings(
                config.get("models", []) if owner_models is None else owner_models,
                models,
            ),
        ],
        "pricing_coverage": pricing_coverage_report(
            models,
            today,
            require_current_pricing=bool(config.get("require_current_pricing")),
        ),
        "smoke_eligibility": smoke_eligibility_report(models, config, today),
        "retirements": retirements,
        "configuration_warnings": [
            *preset_warnings(config, models),
            *discovery_notes,
        ],
        "presets": config.get("presets", []),
        "request": without_credentials(
            config.get("request", {"temperature": 0, "max_output_tokens": 256})
        ),
        "save_responses": config.get("save_responses", False),
        "stop_on": config.get("stop_on", "none"),
    }
    if pricing_evidence:
        plan["pricing_ledger"] = budget["pricing_ledger"]
        plan["pricing_fingerprint"] = budget["pricing_fingerprint"]
    return plan


def _output_retirements(plan: dict[str, Any], today: date) -> list[dict[str, Any]]:
    """The plan's verdicts with the fields only printed output carries."""
    # One verdict per plan model, in order.
    return [
        {
            **entry,
            **output_fields(
                entry["provider"],
                entry["model"],
                entry,
                today,
                bedrock_region(model.get("base_url")),
            ),
        }
        for model, entry in zip(plan["models"], plan["retirements"]["models"])
    ]


def _plan_benchmark(plan: dict[str, Any]) -> Any:
    """The plan's name as a result names it. The plan keeps a null `name`, so
    receipts written for it still verify."""
    return "llm-benchmark" if plan["benchmark"] is None else plan["benchmark"]


def dry_run_output(plan: dict[str, Any], today: date | None = None) -> dict[str, Any]:
    """Copy of a plan for stdout: each row's `base_url` masked, and where each
    model fact came from. Receipts hash the plan, never this copy."""
    today = today or retirement_data.today_utc()
    output = {**plan, "models_data": model_data.active_label()}
    if "benchmark" in plan:
        output["benchmark"] = _plan_benchmark(plan)
    if "retirements" in plan:
        output["retirements"] = {
            **plan["retirements"],
            "models": _output_retirements(plan, today),
        }
    if "pricing_coverage" in plan:
        output["pricing_coverage"] = annotate_coverage(plan["pricing_coverage"], today)
    for key in ("models", "catalog_candidates"):
        if key in output:
            output[key] = [
                {**row, "base_url": mask_base_url(row["base_url"])}
                if "base_url" in row
                else row
                for row in output[key]
            ]
    return output


def _limit_lines(limits: dict[str, Any] | None) -> list[str]:
    if limits is None:
        return []
    caps = []
    if limits["max_requests"] is not None:
        caps.append(f"max_requests {limits['max_requests']}")
    if limits["max_estimated_cost_usd"] is not None:
        caps.append(
            f"max_estimated_cost_usd ${float(limits['max_estimated_cost_usd']):.6f}"
        )
    return [
        *([f"Limits: {'; '.join(caps)}"] if caps else []),
        *(f"Limit breach: {violation}" for violation in limits["violations"]),
    ]


def _raise_limit_breach(plan: dict[str, Any]) -> None:
    """Fail a non-interactive dry run the way the live run would."""
    violations = plan["budget_limits"]["violations"]
    if violations:
        raise ValueError(violations[0])


def _format_dry_run_plan(plan: dict[str, Any]) -> str:
    if len(plan["models"]) <= 10:
        models = ", ".join(
            model_label(model, plan["models"]) for model in plan["models"]
        )
    else:
        providers = Counter(
            model.get("provider", "openai_compatible") for model in plan["models"]
        )
        summary = ", ".join(
            f"{provider}: {count}" for provider, count in providers.items()
        )
        models = f"{len(plan['models'])} selected ({summary})"
    estimated_cost = plan["estimated_cost_usd"]
    maximum_cost = plan["maximum_estimated_cost_usd"]
    cost = (
        "unavailable"
        if estimated_cost is None
        else f"${estimated_cost:.6f} nominal"
        + ("" if maximum_cost is None else f"; up to ${maximum_cost:.6f}")
    )
    lines = [
        "=== RUN PLAN ===",
        f"Benchmark: {_plan_benchmark(plan)}",
        f"Models: {models}",
        f"Tests: {', '.join(plan['tests'])}",
        (
            f"Requests: {plan['requests']} nominal; up to "
            f"{plan['possible_requests']} with {plan['retry_max_attempts']} attempts"
        ),
        f"Cost: {cost}",
        *_limit_lines(plan.get("budget_limits")),
        f"Stop on: {plan['stop_on'] if plan['stop_on'] not in (None, 'none') else 'never'}",
        f"Saved responses: {plan['save_responses']}",
    ]
    coverage = plan.get("pricing_coverage", {})
    ignored = [
        w for w in plan["pricing_warnings"] if w.get("code") == "owner_price_ignored"
    ]
    if coverage and ignored:
        lines.append("Pricing warnings:")
        lines.extend(f"- {w['provider']}/{w['model']}: {w['message']}" for w in ignored)
    if plan["pricing_warnings"] and not coverage:
        warning_count = len(plan["pricing_warnings"])
        lines.append(f"Pricing warnings: {warning_count} models need pricing review.")
        lines.extend(
            f"- {warning['model']}: {warning['message']}"
            for warning in plan["pricing_warnings"][:10]
        )
        if warning_count > 10:
            lines.append(f"- ... and {warning_count - 10} more (use --json for all)")
    if plan["configuration_warnings"]:
        lines.append("Configuration warnings:")
        lines.extend(
            f"- {warning['provider']}/{warning['model']}: {warning['message']}"
            for warning in plan["configuration_warnings"]
        )
    summary = coverage.get("summary", {})
    if any(summary.get(status, 0) for status in ("undated", "unknown", "stale")):
        lines.append(
            "Pricing coverage: "
            f"{summary.get('priced', 0)}/{summary.get('billable', 0)} billable "
            "selected models have dated current pricing."
        )
        if summary.get("exempt", 0):
            lines.append(f"{summary['exempt']} mock fixture(s) are pricing-exempt.")
        lines.extend(
            f"- {entry['provider']}/{entry['model']}"
            f"{model_name_suffix(entry, coverage['models'])} ({entry['status']}): "
            f"{entry['remediation']}"
            for entry in coverage.get("models", [])
            if entry.get("status") != "priced"
        )
    eligibility_report = plan.get("smoke_eligibility", {})
    eligibility = eligibility_report.get("summary", {})
    if eligibility:
        needs_review = eligibility.get("needs_review", 0)
        review_verb = "needs" if needs_review == 1 else "need"
        lines.append(
            "Smoke eligibility: "
            f"{eligibility.get('eligible', 0)} eligible; "
            f"{needs_review} {review_verb} review."
        )
        for entry in eligibility_report.get("models", []):
            if entry.get("eligible"):
                continue
            reason = entry.get("reason", "unknown")
            next_step = eligibility_next_step(entry)
            lines.append(
                f"- {entry.get('provider', 'openai_compatible')}/{entry.get('model')}"
                f"{model_name_suffix(entry, eligibility_report['models'])}: "
                f"{reason} — {next_step}"
            )
        if needs_review:
            lines.append(
                "Eligibility gates `catalog prepare`. It does not block a reviewed "
                "bounded run of text models; a live run refuses models it lists "
                "as refused."
            )
    retirements = plan.get("retirements", {})
    summary_counts = retirements.get("summary", {})
    verdicts = (
        _output_retirements(plan, retirement_data.today_utc())
        if retirements.get("models")
        else []
    )
    flagged = [
        entry
        for entry in verdicts
        if entry["status"] in {"retired", "retiring", "stale", "alias_unmapped"}
    ]
    if flagged:
        unmapped = summary_counts.get("alias_unmapped", 0)
        lines.append(
            "Retirements: "
            f"{summary_counts.get('retired', 0)} retired; "
            f"{summary_counts.get('retiring', 0) + summary_counts.get('stale', 0)} "
            f"retiring or stale; {summary_counts.get('unknown', 0)} unknown"
            f"{f'; {unmapped} alias unmapped' if unmapped else ''}."
        )
        for entry in flagged:
            lines.append(
                f"- {entry['provider']}/{entry['model']}: {_retirement_brief(entry)} — "
                f"{entry['next_step']}"
            )
        lines.extend(
            _next_block(
                retirements, [{"model": e["model"], "retirement": e} for e in flagged]
            )
        )
    _append_expiry_notice(
        lines, retirements.get("snapshot", {}), retirements.get("models", [])
    )
    lines.extend(
        f"Overlay: {message}"
        for entry in verdicts
        if (
            message := cleared_retirement(
                f"{entry['provider']}:{entry['model']}", entry
            )
        )
    )
    return "\n".join(lines) + "\n"


def _migrate_pointer(retirements: dict[str, Any], config_path: Path | None) -> str:
    """A text-only pointer to `migrate` where the report names a replacement to preview."""
    if config_path is None or not retirements.get("next_commands"):
        return ""
    name = (
        "migrate.json"
        if config_path.name != "migrate.json"
        else "migrate-candidate.json"
    )
    target = shlex.quote(str(config_path.with_name(name)))
    return (
        "Next: preview the provider-named replacements without a provider call: "
        f"{_display_command()} migrate {shlex.quote(str(config_path))} "
        f"--output {target}{models_data_flag()}\n"
    )


def _budget_config(
    config: dict[str, Any], profile_selector: str | None
) -> dict[str, Any]:
    budget_config = dict(config)
    if profile_selector:
        budget_config["profiles"] = profile_selector
    return budget_config


def _load_config_env_file(
    config_path: Path, args: argparse.Namespace, config: dict[str, Any] | None = None
) -> dict[str, Any]:
    config = config if config is not None else load_config(config_path)
    env_file, _source = resolve_config_env_file(
        config_path,
        config,
        explicit=args.env_file,
        no_env_file=args.no_env_file,
    )
    if env_file is None:
        return {"source": "disabled", "path": None, "loaded": set(), "before": set()}
    before = set(os.environ)
    loaded = env.load_env_file(env_file) or set()
    return {
        "source": _source,
        "path": str(env_file),
        "status": "present" if env_file.exists() else "missing_file",
        "loaded": loaded,
        "before": before,
    }


def _load_quick_env_file(args: argparse.Namespace) -> None:
    if args.no_env_file:
        return
    env_file = args.env_file or Path.cwd() / ".env.production"
    env.load_env_file(env_file)


def _starter_config() -> dict[str, Any]:
    return {
        "name": "first-run",
        "prompt": "Reply with ok.",
        "validation": {"exact": "ok"},
        "models": [
            {
                "name": "local-mock",
                "provider": "mock",
                "model": "local",
                "response": "ok",
                "input_cost_per_million": 0,
                "output_cost_per_million": 0,
            }
        ],
        "repetitions": 1,
        "warmups": 0,
        "save_responses": False,
    }


# Mistral Large 4 rejects temperature 0 unless top_p is 1; only its section reads this.
SMOKE_REQUEST: dict[str, Any] = {
    "temperature": 0,
    "max_output_tokens": 128,
    "provider_options": {"mistral": {"top_p": 1}},
}


def _starter_request(provider: str) -> dict[str, Any]:
    request = dict(SMOKE_REQUEST)
    if provider != "mistral":
        request.pop("provider_options")
    return request


def _provider_starter_config(
    provider: str, model: str, api_key_env: str, env_file: str | None = None
) -> dict[str, Any]:
    if provider == "foundry":
        raise ValueError(
            "no starter for foundry: every resource has its own base_url; "
            "copy examples/foundry-mai-thinking-1.json and set base_url"
        )
    if provider == "bedrock":
        raise ValueError(
            "no starter for bedrock: every Region has its own base_url; "
            "copy examples/bedrock-amazon-ergo-1.0.json and set base_url"
        )
    if provider not in PROVIDER_DEFAULTS or provider in {"mock", "openai_compatible"}:
        raise ValueError(f"unsupported starter provider {provider!r}")
    if not model.strip():
        raise ValueError("--model must not be empty")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", api_key_env):
        raise ValueError("--api-key-env must be a valid environment variable name")
    config: dict[str, Any] = {
        "name": f"{provider}-starter",
        "prompt": "Reply with ok.",
        "validation": {"exact": "ok"},
        "validation_fixtures": [
            {"name": "accepted-label", "response": "ok", "expect": "pass"},
            {"name": "rejected-label", "response": "not ok", "expect": "fail"},
        ],
        "models": [
            {
                "name": f"{provider}-{model}",
                "provider": provider,
                "model": model,
                "api_key_env": api_key_env,
            }
        ],
        "repetitions": 1,
        "warmups": 0,
        "concurrency": 1,
        "max_requests": 3,
        "max_estimated_cost_usd": 0.05,
        "save_responses": "failures",
        "request": _starter_request(provider),
    }
    if env_file is not None:
        config["env_file"] = env_file
    return config


def _write_starter_config(
    path: Path, config: dict[str, Any] | None = None, *, force: bool = False
) -> None:
    if force and path.is_symlink():
        raise ValueError(f"{path} is a symbolic link; refusing to replace it")
    if path.exists() and not force:
        raise ValueError(f"{path} already exists; refusing to overwrite it")
    mode = path.stat().st_mode & 0o777 if force and path.exists() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            if mode is not None:
                os.fchmod(handle.fileno(), mode)
            json.dump(config or _starter_config(), handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if force:
            os.replace(temporary_path, path)
        else:
            try:
                os.link(temporary_path, path)
            except FileExistsError as exc:
                raise ValueError(
                    f"{path} already exists; refusing to overwrite it"
                ) from exc
            temporary_path.unlink()
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def _write_env_example(path: Path, api_key_env: str) -> None:
    if path.is_symlink():
        raise ValueError(f"{path} is a symbolic link; refusing to write through it")
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(
                "# Set this value locally or as a CI secret. "
                "Never commit real credentials.\n"
                f'{api_key_env}=""\n'
            )
    except FileExistsError as exc:
        raise ValueError(f"{path} already exists; refusing to overwrite it") from exc


def _refresh_hint(instructions: Path) -> str:
    """How to rewrite the managed block without overwriting a benchmark config."""
    unused = Path("unused-benchmark.json")
    number = 1
    while unused.exists() or unused.is_symlink():
        number += 1
        unused = Path(f"unused-benchmark-{number}.json")
    command = (
        f"{_display_command()} init {unused} "
        f"--agent-instructions {shlex.quote(str(instructions))}"
    )
    return (
        f"To refresh it, run `{printable(command)}`, then delete {unused}. "
        "Do not use --force on your own config: it overwrites it."
    )


def _warn_retired_model(provider: str, model: str) -> None:
    """Say on stderr that a new starter names a retired or retiring model."""
    today = retirement_data.today_utc()
    verdict = retirement_verdict(provider, model, today)
    if verdict["status"] not in {"retired", "retiring"}:
        name = f"{provider}:{model}"
        entry = {**verdict, **output_fields(provider, model, verdict, today, None)}
        message = cleared_retirement(name, entry)
        overlay = model_data.active()
        if (
            overlay is not None
            and entry.get("bundled_status") in {"retired", "retiring"}
            and entry["status"] == "stale"
        ):
            message = (
                f"{name} is {entry['bundled_status']} in the bundled snapshot; "
                f"the row in {overlay.label} is stale"
            )
        if message:
            print(redact_secrets(printable(f"Overlay: {message}")), file=sys.stderr)
        return
    line = f"Warning: {provider}:{model} is {_retirement_phrase(verdict)}"
    if verdict.get("replacement_status") in {"retired", "retiring"}:
        line += f"; {verdict['replacement']} is itself {verdict['replacement_status']}"
    print(redact_secrets(printable(line)), file=sys.stderr)


def _init_main(argv: list[str]) -> None:
    parser = _Parser(prog=f"{_display_command()} init")
    parser.add_argument("path", nargs="?", type=Path, default=Path("benchmark.json"))
    parser.add_argument("--template", choices=("mock", "provider"), default="mock")
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("--api-key-env")
    parser.add_argument(
        "--env-file",
        type=Path,
        help="reference an existing env file relative to the new benchmark config",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="prompt for a provider starter configuration and optional env-file reference",
    )
    parser.add_argument("--write-env-example", action="store_true")
    parser.add_argument(
        "--agent-instructions",
        type=Path,
        help="opt in to a managed preflight block in this instruction file",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="check the managed instruction block for drift without writing files",
    )
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    if args.interactive:
        if args.template != "provider":
            parser.error("--interactive requires --template provider")
        entered_path = _interactive_input(
            f"Benchmark config path [{args.path}]: "
        ).strip()
        if entered_path:
            args.path = Path(entered_path)
        for attribute, label in (
            ("provider", "Provider"),
            ("model", "Model"),
            ("api_key_env", "API key environment variable"),
        ):
            if getattr(args, attribute) is None:
                value = _interactive_input(f"{label}: ").strip()
                if not value:
                    parser.error(f"{label.lower()} is required")
                setattr(args, attribute, value)
        if args.env_file is None:
            entered_env_file = _interactive_input(
                "Existing env file relative to the config (blank for default): "
            ).strip()
            if entered_env_file:
                args.env_file = Path(entered_env_file)
    if args.check:
        if args.agent_instructions is None:
            parser.error("--check requires --agent-instructions PATH")
        current, expected = _prepare_instruction_block(args.agent_instructions)
        if current != expected:
            print("Managed agent instruction block has drifted.", file=sys.stderr)
            print(_refresh_hint(args.agent_instructions), file=sys.stderr)
            raise SystemExit(1)
        print("Managed agent instruction block is current.")
        return
    if (
        args.agent_instructions is not None
        and args.agent_instructions.resolve() == args.path.resolve()
    ):
        parser.error("--agent-instructions must differ from the benchmark config path")
    if args.path.exists() and args.path.is_dir():
        parser.error("destination must be a file, not a directory")
    if args.template == "mock":
        if args.write_env_example:
            parser.error("--write-env-example requires --template provider")
        if any((args.provider, args.model, args.api_key_env, args.env_file)):
            parser.error("provider options require --template provider")
        config = _starter_config()
        live = False
    else:
        if not all((args.provider, args.model, args.api_key_env)):
            parser.error(
                "--template provider requires --provider, --model and --api-key-env"
            )
        try:
            if args.env_file is not None:
                resolve_config_env_file(args.path, {"env_file": str(args.env_file)})
            config = _provider_starter_config(
                args.provider,
                args.model,
                args.api_key_env,
                str(args.env_file) if args.env_file is not None else None,
            )
        except ValueError as exc:
            parser.error(str(exc))
        # Read before anything is written: an invalid file stops the command.
        overlay = _load_models_data(parser, None)
        live = True
    if args.path.exists() and not args.force:
        parser.error(f"{args.path} already exists; refusing to overwrite it")
    if args.force and args.path.is_symlink():
        parser.error(f"{args.path} is a symbolic link; refusing to replace it")
    env_example = args.path.parent / ".env.example"
    if args.write_env_example and env_example.is_symlink():
        parser.error(f"{env_example} is a symbolic link; refusing to write through it")
    if args.write_env_example and env_example.exists():
        parser.error(f"{env_example} already exists; refusing to overwrite it")
    instruction_content: str | None = None
    if args.agent_instructions is not None:
        _, instruction_content = _prepare_instruction_block(args.agent_instructions)
    _write_starter_config(args.path, config, force=args.force)
    if args.write_env_example:
        _write_env_example(env_example, args.api_key_env)
    if instruction_content is not None:
        _write_instruction_block(args.agent_instructions, instruction_content)
    command = _display_command()
    print(f"Created {args.path}")
    if live:
        print("Live provider starter: review the plan before paid requests.")
        print(f"Next: {command} {args.path} --contract-check")
        print(f"Then: {command} {args.path} --doctor")
        print(f"Then: {command} {args.path} --smoke --dry-run")
        with model_data.applied(overlay):
            _warn_retired_model(args.provider, args.model)
    else:
        print(f"Run the no-key demo: {command} {args.path} --no-save")
        print(f"Explore interactively: {command} {args.path} --interactive")


def _require_alias_objects(config: dict[str, Any]) -> None:
    used = [model for model in config.get("models", []) if isinstance(model, str)]
    if not used:
        return
    aliases = config.get("aliases")
    if not isinstance(aliases, dict):
        aliases = {}
    for name in dict.fromkeys(used):
        alias = aliases.get(name)
        if not isinstance(alias, dict) or "model" not in alias:
            raise ValueError(f"aliases.{name} must be an object with 'model'")


def _with_priced_rows(
    config: dict[str, Any], priced: list[dict[str, Any]]
) -> dict[str, Any]:
    """Put each priced row back where it came from: alias definition or list slot."""
    updated = copy.deepcopy(config)
    for index, (raw, row) in enumerate(zip(config.get("models", []), priced)):
        if isinstance(raw, str):
            updated["aliases"][raw] = row
        else:
            updated["models"][index] = row
    return updated


def _pricing_refresh_main(argv: list[str]) -> None:
    parser = _Parser(prog=f"{_display_command()} pricing-refresh")
    parser.add_argument("config", type=Path)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--provider", choices=("openrouter",))
    parser.add_argument("--max-age-days", type=int, default=30)
    args = parser.parse_args(argv)
    if args.max_age_days < 0:
        parser.error("--max-age-days must be zero or greater")
    config = load_config(args.config)
    _require_alias_objects(config)
    resolved = apply_model_aliases(config)
    providers = {args.provider} if args.provider else {"openrouter"}
    sources = [
        {**source, "limit": 1000, "api_key_env": None}
        for source in config.get("discovery", [])
        if source.get("provider") in providers
    ]
    if not sources and any(
        model.get("provider") == "openrouter" for model in resolved.get("models", [])
    ):
        sources = [{"provider": "openrouter", "limit": 1000, "api_key_env": None}]
    catalog: list[dict[str, Any]] = []
    if not args.offline:
        for source in sources:
            catalog.extend(model_catalog.discover_models(source))
    resolution = resolve_pricing(
        resolved.get("models", []),
        {
            "catalog": catalog,
            "source_url": "https://openrouter.ai/api/v1/models",
        }
        if catalog
        else None,
    )
    models = resolution["models"]
    payload = {
        "ok": True,
        "changes": resolution["changes"],
        "written": args.write,
        "offline": args.offline,
        "pricing_fingerprint": resolution["fingerprint"],
        "pricing_warnings": pricing_freshness_report(
            models,
            max_age_days=args.max_age_days,
            enforce_override_freshness=bool(config.get("require_current_pricing")),
        )["warnings"],
        "pricing_coverage": pricing_coverage_report(
            models,
            max_age_days=args.max_age_days,
            require_current_pricing=bool(config.get("require_current_pricing")),
        ),
    }
    if args.write:
        _write_starter_config(
            args.config, _with_priced_rows(config, models), force=True
        )
    print(
        json.dumps(payload, indent=2)
        if args.json
        else "\n".join(
            [f"Pricing changes: {len(payload['changes'])}"]
            + [
                f"- {change['provider']}:{change['model']}: "
                f"{change['before']} -> {change['after']}"
                for change in payload["changes"]
            ]
        )
    )


def _display_command() -> str:
    if Path(sys.argv[0]).name in {"cli.py", "__main__.py"}:
        return "python3 -m llm_preflight"
    return "llm-preflight"


class _Parser(argparse.ArgumentParser):
    """Report a usage error as one line plus a pointer to `--help`."""

    def error(self, message: str) -> NoReturn:
        self.exit(
            2,
            f"{self.prog}: error: {message}\nrun {self.prog} --help for usage\n",
        )


def _result_exit_code(result: dict[str, object]) -> int:
    decision = result.get("decision")
    if isinstance(decision, dict) and isinstance(decision.get("state"), str):
        if decision["state"] == "inconclusive":
            return 3
        return 0 if decision["state"] == "pass" else 1
    return 1 if result_failed(result) else 0


def _format_catalog_watch(payload: dict[str, Any]) -> str:
    eligibility = payload.get("smoke_eligibility", {}).get("summary", {})
    needs_review = eligibility.get("needs_review", 0)
    review_verb = "needs" if needs_review == 1 else "need"
    eligibility_line = (
        "Smoke eligibility: "
        f"{eligibility.get('eligible', 0)} eligible; "
        f"{needs_review} {review_verb} review.\n"
        if eligibility
        else ""
    )
    if payload["initialized"]:
        categories = ", ".join(
            f"{kind}: {count}" for kind, count in payload["categories"].items()
        )
        return (
            f"Catalog snapshot initialized: {payload['snapshot']}\n"
            f"Tracked models: {payload['models']}\n"
            f"Categories: {categories}\n"
            + eligibility_line
            + "Run this command again after providers update their catalogs.\n"
        )
    lines = [f"Catalog updated: {payload['snapshot']}"]
    lines.append(
        "Categories: "
        + ", ".join(f"{kind}: {count}" for kind, count in payload["categories"].items())
    )
    if eligibility:
        lines.append(eligibility_line.rstrip())
    for label in ("added", "removed", "renamed", "changed"):
        items = payload["diff"][label]
        lines.append(f"{label.title()}: {len(items)}")
        for item in items:
            model = item.get("model", "")
            provider = item.get("provider", "")
            detail = f" ({', '.join(item['fields'])})" if item.get("fields") else ""
            lines.append(f"  {provider}:{model}{detail}")
    return "\n".join(lines) + "\n"


def _select_numbered_models(
    models: list[dict[str, Any]], answer: str, default_all: bool
) -> list[dict[str, Any]]:
    answer = answer.strip().casefold()
    if not answer:
        return list(models) if default_all else []
    if answer == "all":
        return list(models)
    indexes = set()
    for item in [part.strip() for part in answer.split(",") if part.strip()]:
        if item.isdigit():
            indexes.update(_selected_numbers(item, len(models)))
            continue
        provider, separator, family = item.partition("/")
        provider_matches = {
            index
            for index, model in enumerate(models)
            if model.get("provider", "openai_compatible").casefold()
            == provider.casefold()
        }
        exact_matches = {
            index
            for index in provider_matches
            if separator and models[index]["model"].casefold() == family.casefold()
        }
        matches = exact_matches or {
            index
            for index in provider_matches
            if not separator
            or models[index]["model"].casefold().startswith(family.casefold() + "/")
            or models[index]["model"].casefold().startswith(family.casefold() + "-")
        }
        if not matches:
            raise ValueError(
                "select model numbers, a provider, provider/family, or all"
            )
        indexes.update(matches)
    return [model for index, model in enumerate(models) if index in indexes]


def interactive_catalog_candidate_selection(
    candidates: list[dict[str, Any]],
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> list[dict[str, Any]]:
    """Choose a small text-generation candidate set in two readable stages."""
    eligible = [
        model
        for model in candidates
        if classify_catalog_model(model)["catalog_type"] in {"text-ready", "text-chat"}
    ]
    if not eligible:
        output_fn("No text-generation candidates are available.")
        return []
    providers = list(
        dict.fromkeys(model.get("provider", "openai_compatible") for model in eligible)
    )
    output_fn("=== Choose a provider ===")
    output_fn(
        "Only text-ready models are shown; candidates need a separate one-request probe."
    )
    for index, provider in enumerate(providers, 1):
        count = sum(
            model.get("provider", "openai_compatible") == provider for model in eligible
        )
        label = "model" if count == 1 else "models"
        output_fn(f"  {index}. {provider} — {count} text-generation {label}")
    provider_answer = input_fn("Choose provider numbers/names, or Enter to cancel: ")
    selected_providers = _select_numbered_models(
        [{"provider": provider, "model": provider} for provider in providers],
        provider_answer,
        default_all=False,
    )
    if not selected_providers:
        output_fn("Cancelled.")
        return []
    provider_names = {item["provider"] for item in selected_providers}
    visible = [
        model
        for model in eligible
        if model.get("provider", "openai_compatible") in provider_names
    ]
    output_fn("")
    output_fn("=== Choose models to test ===")
    for index, model in enumerate(visible, 1):
        output_fn(f"  {index}. {model['provider']}:{model['model']}")
    return _select_numbered_models(
        visible,
        input_fn("Choose model numbers, provider/family, or Enter to cancel: "),
        default_all=False,
    )


def interactive_watch_selection(
    watch_config: dict[str, Any],
    approved_config: dict[str, Any],
    candidates: list[dict[str, Any]],
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> tuple[dict[str, Any], str | None, bool] | None:
    """Choose models to try and compare without modifying approval state."""
    output_fn("=== Models to try ===")
    for index, model in enumerate(candidates, 1):
        output_fn(
            f"  {index}. {model.get('provider', 'openai_compatible')}:{model['model']}"
        )
    selected_candidates = _select_numbered_models(
        candidates,
        input_fn(
            "Choose models to try (numbers, provider, provider/family, or all) "
            "or Enter to cancel: "
        ),
        default_all=False,
    )
    if not selected_candidates:
        output_fn("Cancelled.")
        return None

    incumbents = approved_config.get("models", [])
    output_fn("")
    output_fn("=== Your current models ===")
    output_fn("These are not changed; they are only used for comparison.")
    for index, model in enumerate(incumbents, 1):
        output_fn(
            f"  {index}. {model.get('provider', 'openai_compatible')}:{model['model']}"
        )
    selected_incumbents = _select_numbered_models(
        incumbents,
        input_fn(
            "Choose models to compare against "
            "(numbers, provider, provider/family, or all) [all]: "
        ),
        default_all=True,
    )

    output_fn("")
    output_fn("=== Tests ===")
    output_fn(
        "  Recommended: agent-smoke — five production-shaped functional checks; "
        "excludes load."
    )
    tests = [(profile["name"], profile["description"]) for profile in BUILTIN_PROFILES]
    tests.extend(
        (prompt["name"], prompt.get("description", "Custom prompt test."))
        for prompt in watch_config.get("prompts", [])
    )
    for index, (name, description) in enumerate(tests, 1):
        output_fn(f"  {index}. {name} — {description}")
    answer = input_fn(
        "Select tests (numbers/names/agent-smoke/all) or Enter for the config prompt: "
    ).strip()
    if answer.casefold() == "all":
        selected_tests = ",".join(
            profile["name"]
            for profile in BUILTIN_PROFILES
            if "concurrency_levels" not in profile
        )
    elif answer:
        selected_names: list[str] = []
        for item in [part.strip() for part in answer.split(",") if part.strip()]:
            if item.isdigit():
                selected_names.extend(
                    tests[index][0] for index in _selected_numbers(item, len(tests))
                )
            else:
                selected_names.append(item)
        selected_tests = ",".join(selected_names)
    else:
        selected_tests = None
        if "prompt" not in watch_config:
            raise ValueError("select a test or configure a top-level prompt")
    smoke = input_fn("Use smoke mode? [Y/n]: ").strip().casefold() not in {"n", "no"}
    selected_approved = {"models": selected_incumbents}
    config = build_candidate_config(
        watch_config, selected_approved, selected_candidates
    )
    return config, selected_tests, smoke


def confirm_interactive_budget(
    config: dict[str, Any],
    profile_selector: str | None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    color: bool = False,
) -> bool:
    """Require explicit consent before exceeding only the retry-safe request cap."""
    budget_config = _budget_config(config, profile_selector)
    try:
        check_budget(budget_config)
        return True
    except ValueError as exc:
        budget = estimate_budget(budget_config)
        max_requests = budget_config.get("max_requests")
        request_limit_exceeded = max_requests is not None and budget[
            "possible_requests"
        ] > int(max_requests)
        if not request_limit_exceeded:
            output_fn(f"Cannot run this plan: {exc}")
            return False

        without_request_limit = dict(budget_config)
        without_request_limit.pop("max_requests", None)
        try:
            check_budget(without_request_limit)
        except ValueError as remaining_error:
            output_fn(f"Cannot run this plan: {remaining_error}")
            return False

        output_fn(_style("=== RETRY RISK ===", "1;33", color))
        output_fn(
            f"This plan has {budget['requests']} normal request"
            f"{'s' if budget['requests'] != 1 else ''} and may make up to "
            f"{budget['possible_requests']} with retries."
        )
        output_fn(_style(f"Your max_requests limit is {max_requests}.", "1;31", color))
        required = f"ACCEPT {budget['possible_requests']}"
        while True:
            answer = input_fn(
                "Type "
                + _style(required, "1;33", color)
                + " to accept the retry risk, or Enter to cancel: "
            ).strip()
            if answer == required:
                break
            if not answer:
                output_fn("Cancelled.")
                return False
            output_fn(
                f"That does not match {required}. Try again or press Enter to cancel."
            )
        config.pop("max_requests", None)
        return True


def _missing_discovery_keys(config: dict[str, Any]) -> list[str]:
    """Return every configured discovery credential that is not available."""
    missing = []
    for source in config.get("discovery", []):
        provider = source.get("provider", "openai_compatible")
        key_env = source.get(
            "api_key_env", PROVIDER_DEFAULTS.get(provider, {}).get("api_key_env")
        )
        if key_env and not os.environ.get(key_env) and key_env not in missing:
            missing.append(key_env)
    return missing


_CATALOG_WORKSPACE_ENTRIES = (
    "watch.json",
    "approved.json",
    ".env.production",
    "results",
    "candidates.json",
    ".llm-preflight",
)


def _ignore_catalog_workspace(directory: Path) -> None:
    """Keep a catalog workspace out of git without hiding the user's own files.

    A directory that is new, or holds only workspace files, ignores everything.
    Any other directory gets a ``.gitignore`` naming only the workspace files.
    """
    gitignore = directory / ".gitignore"
    if gitignore.is_symlink():
        raise ValueError(".gitignore path must not be a symbolic link")
    others = (
        {entry.name for entry in directory.iterdir()}
        - set(_CATALOG_WORKSPACE_ENTRIES)
        - {".gitignore"}
        if directory.is_dir()
        else set()
    )
    if not others:
        if not gitignore.exists():
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_private_text(gitignore, "*\n", label=".gitignore")
        return
    existing = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    present = {line.strip() for line in existing.splitlines()}
    missing = [
        f"/{name}"
        for name in _CATALOG_WORKSPACE_ENTRIES
        if f"/{name}" not in present and f"/{name}/" not in present
    ]
    if missing:
        separator = "" if not existing or existing.endswith("\n") else "\n"
        gitignore.write_text(
            existing + separator + "\n".join(missing) + "\n", encoding="utf-8"
        )


def _create_catalog_env_file(env_path: Path) -> None:
    """Reuse a project-level env file instead of copying credentials."""
    shared_env = env_path.parent.parent / ".env.production"
    if env_path.is_symlink() and not env_path.exists():
        env_path.unlink()
    if shared_env.is_file():
        env_path.symlink_to(os.path.relpath(shared_env, env_path.parent))
        return
    write_private_text(env_path, _ENV_TEMPLATE, label=".env.production")


def _removal_notice(old: str, use: str) -> None:
    command = _display_command()
    print(f"{command}: notice: 3.0.0 removes {old}; use {use}", file=sys.stderr)


def _refresh_removal_notice(args: argparse.Namespace) -> None:
    """Name the paid flags of `catalog refresh` that were given, and the way on."""
    given = {
        "--test": args.test,
        "--interactive": args.interactive,
        "--smoke": args.smoke,
        "--tests": args.tests is not None,
        "--dry-run": args.dry_run,
        "--no-save": args.no_save,
        "--output-dir": args.output_dir is not None,
    }
    removed = [flag for flag, used in given.items() if used]
    if not removed:
        return
    command = _display_command()
    run = [command, "CANDIDATES"]
    if args.interactive:
        run.append("--interactive")
        if not args.no_save:  # a run refuses --approve-to without a saved result
            run += ["--approve-to", "APPROVED"]
    if args.smoke:
        run.append("--smoke")
    if args.tests is not None and not args.interactive:  # the session asks
        run += ["--tests", "LIST"]
    if args.dry_run:
        run.append("--dry-run")
    if args.no_save:
        run.append("--no-save")
    if args.output_dir is not None:
        run += ["--output-dir", "DIR"]
    _removal_notice(
        f"{', '.join(removed)} from catalog refresh",
        f"{command} catalog prepare WATCH_CONFIG --against APPROVED "
        f"--output CANDIDATES, then {' '.join(run)}",
    )


def _watch_new_main(
    argv: list[str], prog: str | None = None, *, include_approved: bool = False
) -> None:
    parser = _Parser(prog=prog, description="Watch provider catalogs for new models")
    parser.add_argument("config", type=Path, help="watch benchmark JSON configuration")
    parser.add_argument("--snapshot", type=Path, help="local catalog snapshot path")
    parser.add_argument(
        "--write-config",
        type=Path,
        help="write a regular benchmark config for newly discovered models",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="replace an existing candidate config (only with --write-config)",
    )
    parser.add_argument(
        "--all-unapproved",
        action="store_true",
        help="with --write-config, include all currently unapproved models",
    )
    parser.add_argument(
        "--select-candidates",
        action="store_true",
        help="choose a small text-generation candidate set before writing config",
    )
    parser.add_argument("--test", action="store_true", help="compare new candidates")
    parser.add_argument(
        "--against", type=Path, help="approved benchmark JSON configuration"
    )
    parser.add_argument("--tests", help="comma-separated built-in or custom tests")
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--interactive", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-save", action="store_true")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--no-env-file", action="store_true")
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args(argv)
    _refresh_removal_notice(args)
    args.output_dir = args.output_dir or Path("results")
    if args.no_env_file and args.env_file:
        parser.error("--no-env-file cannot be combined with --env-file")
    if (args.test or args.interactive or args.write_config) and not args.against:
        parser.error("--test, --interactive, and --write-config require --against")

    def ui_output(message: str) -> None:
        print(redact_secrets(message), file=sys.stderr if args.json else sys.stdout)

    def ui_input(prompt: str) -> str:
        return _interactive_input(redact_secrets(prompt), json_output=args.json)

    _load_config_env_file(args.config, args)
    watch_config = apply_provider_presets(apply_model_aliases(load_config(args.config)))
    missing_keys = _missing_discovery_keys(watch_config)
    if missing_keys:
        keys = ", ".join(missing_keys)
        raise ValueError(
            f"catalog refresh needs these API keys: {keys}. Add them to "
            f"{args.config.parent / '.env.production'} and run refresh again"
        )
    ledger_path = args.config.parent / ".llm-preflight" / "capabilities.json"
    models = capability_ledger.apply_probe_evidence(
        model_catalog.resolve_models(watch_config), load_ledger(ledger_path)
    )
    snapshot_path = args.snapshot or default_snapshot_path(args.config)
    previous = load_snapshot(snapshot_path)
    current = snapshot_catalog(models)
    diff = catalog_diff(previous, current) if previous is not None else None
    payload = {
        "snapshot": str(snapshot_path),
        "models": len(current),
        "categories": dict(
            sorted(
                Counter(
                    model.get("catalog_type", "unknown") for model in current
                ).items()
            )
        ),
        "initialized": previous is None,
        "diff": diff,
        "smoke_eligibility": smoke_eligibility_report(models, watch_config),
    }
    if not args.test and not args.interactive and not args.write_config:
        save_snapshot(snapshot_path, models)
        print(
            json.dumps(payload, indent=2)
            if args.json
            else _format_catalog_watch(payload)
        )
        return
    approved_config = _load_approved_routes(args.against)
    if any(
        not isinstance(model["model"], str)
        for model in approved_config.get("models", [])
    ):
        raise ValueError(_APPROVED_NEEDS_MODEL)
    approved_models = approved_config.setdefault("models", [])
    if args.write_config:
        if args.all_unapproved:
            approved_keys = {
                (item.get("provider", "openai_compatible"), item["model"])
                for item in approved_config.get("models", [])
            }
            candidates = [
                model
                for model in models
                if (model.get("provider", "openai_compatible"), model["model"])
                not in approved_keys
            ]
        else:
            candidate_keys = {
                (item.get("provider", "openai_compatible"), item["model"])
                for item in (diff["added"] if diff is not None else [])
            }
            candidates = [
                model
                for model in models
                if (model.get("provider", "openai_compatible"), model["model"])
                in candidate_keys
            ]
        eligibility = smoke_eligibility_report(candidates, watch_config)
        eligible_keys = {
            (entry["provider"], entry["model"])
            for entry in eligibility["models"]
            if entry["eligible"]
        }
        candidates = [
            model
            for model in candidates
            if (model.get("provider", "openai_compatible"), model["model"])
            in eligible_keys
        ]
        if not candidates:
            print(
                "No smoke-eligible models to write; review catalog refresh JSON for reasons.",
                file=sys.stderr,
            )
            return
        if args.select_candidates:
            candidates = interactive_catalog_candidate_selection(
                candidates, input_fn=_interactive_input
            )
            if not candidates:
                return
        if args.write_config.exists() and not args.replace:
            raise ValueError(
                f"{args.write_config} already exists; use --replace to update it"
            )
        config = without_prompt_files(watch_config)
        config["models"] = catalog_output(candidates)
        config["discovery"] = []
        plan = redact_secrets(config)
        if include_approved:
            # As written in APPROVED: a masked header value would be sent as is.
            plan["models"] = approved_models + plan["models"]
        args.write_config.write_text(
            json.dumps(plan, indent=2) + "\n", encoding="utf-8"
        )
        print(f"Wrote candidate benchmark config to {args.write_config}")
        return
    if args.interactive:
        approved_keys = {
            (item.get("provider", "openai_compatible"), item["model"])
            for item in approved_config.get("models", [])
        }
        candidates = [
            model
            for model in models
            if (model.get("provider", "openai_compatible"), model["model"])
            not in approved_keys
        ]
        ui_output(
            f"Catalog refreshed: {len(models)} discovered; "
            f"{len(approved_keys)} approved; {len(candidates)} available for review."
        )
        if not candidates:
            ui_output("Every discovered model is already approved.")
            return
        selection = interactive_watch_selection(
            watch_config,
            approved_config,
            candidates,
            input_fn=ui_input,
            output_fn=ui_output,
        )
        if selection is None:
            return
        config, args.tests, smoke = selection
        config["_source_config_path"] = str(args.config.resolve())
        config["_config_dir"] = str(args.config.resolve().parent)
        if smoke or args.smoke:
            args.smoke = True
            config = apply_smoke_mode(config)
            config.setdefault("save_responses", "failures")
        final_selection = interactive_selection(
            config,
            input_fn=ui_input,
            output_fn=ui_output,
            color=sys.stdout.isatty() and not args.json,
            clear_fn=_clear_screen if sys.stdout.isatty() and not args.json else None,
            selected_models=config["models"],
            selected_profile_selector=args.tests if args.tests is not None else "",
            prepare_only=args.dry_run,
            workflow=True,
        )
        if final_selection is None:
            return
        config, args.tests = final_selection
        if config.pop("_interactive_action", None) == "preview":
            args.dry_run = True
    else:
        candidate_keys = {
            (item.get("provider", "openai_compatible"), item["model"])
            for item in (diff["added"] if diff is not None else models)
        }
        candidates = [
            model
            for model in models
            if (model.get("provider", "openai_compatible"), model["model"])
            in candidate_keys
        ]
        if not candidates:
            print("No new catalog candidates to test.", file=sys.stderr)
            return
        config = build_candidate_config(watch_config, approved_config, candidates)
    if args.smoke and not args.interactive:  # the session applied it already
        config = apply_smoke_mode(config)
        config.setdefault("save_responses", "failures")
    if args.dry_run:
        plan = dry_run_plan(config, args.tests)
        plan["catalog_candidates"] = catalog_output(candidates)
        if args.json:
            print(json.dumps(redact_secrets(dry_run_output(plan)), indent=2))
        elif not args.interactive:  # an interactive session already printed the plan
            print(redact_secrets(_format_dry_run_plan(plan)))
        if not args.interactive:
            _raise_limit_breach(plan)
        return
    if not args.interactive:
        check_budget(_budget_config(config, args.tests))
    with _result_dir_lock(args.output_dir, enabled=not args.no_save):
        result = runner.redact_result(
            runner.run_benchmark(
                config,
                profile_selector=args.tests,
                selection={
                    "tests": canonical_test_selector(args.tests)
                    if args.tests
                    else None,
                    "smoke": bool(args.smoke),
                },
            )
        )
    path = None if args.no_save else runner.save_result(result, args.output_dir)
    print(json.dumps(result, indent=2) if args.json else runner.console_report(result))
    if path is not None:
        print(f"Saved raw result to {path}", file=sys.stderr)
    save_snapshot(snapshot_path, models)
    if args.interactive and path is not None and _result_exit_code(result) == 0:
        candidate_keys = {
            (model.get("provider", "openai_compatible"), model["model"])
            for model in candidates
        }
        passing = [
            model
            for model in result["models"]
            if _result_exit_code(result) == 0
            and (model.get("provider", "openai_compatible"), model["model"])
            in candidate_keys
            and not model_failed(model)
        ]
        if passing:
            ui_output("Passing candidates:")
            for index, model in enumerate(passing, 1):
                ui_output(f"  {index}. {model['provider']}:{model['model']}")
            answer = ui_input("Approve a candidate number, or Enter to skip: ").strip()
            if answer.isdigit() and 1 <= int(answer) <= len(passing):
                model = passing[int(answer) - 1]
                answer = (
                    ui_input(f"Approve {model['provider']}:{model['model']}? [y/N]: ")
                    .strip()
                    .casefold()
                )
                if answer in {"y", "yes"}:
                    with redirect_stdout(sys.stderr) if args.json else nullcontext():
                        _approve_model_main(
                            [
                                f"{model['provider']}:{model['model']}",
                                "--from",
                                str(path),
                                "--approved",
                                str(args.against),
                            ]
                        )
    if exit_code := _result_exit_code(result):
        raise SystemExit(exit_code)


_PRICE_KEYS = (
    "input_cost_per_million",
    "output_cost_per_million",
    "cached_input_cost_per_million",
    "cache_write_input_cost_per_million",
    "pricing_tiers",
    "pricing_metadata",
)


def _configured_settings(model: dict[str, Any], source_config: Any) -> dict[str, Any]:
    """What the config that ran set for a result model, which its row may drop.

    The route stays the row's, and prices from models data are left for the
    next run to read again, as `--replay` does.
    """
    entry = _matching_source_model(model, source_config)
    # It also matches by name alone, which can be another provider's model.
    if (entry.get("provider") or "openai_compatible", entry.get("model")) != (
        model.get("provider"),
        model.get("model"),
    ):
        return {}
    dropped = {"base_url", *(_PRICE_KEYS if _priced_by_overlay(entry) else ())}
    return {key: value for key, value in entry.items() if key not in dropped}


def _live_run_reads_id_as_text(model: dict[str, Any]) -> bool:
    """Whether a live run on this route needs the model ID to be text.

    OpenAI reads it to build the request. Foundry reads it to look up a bundled
    price, which an entry with both of its own prices skips.
    """
    if model.get("provider") == "foundry":
        prices = ("input_cost_per_million", "output_cost_per_million")
        return any(model.get(key) is None for key in prices)
    return model.get("provider") == "openai"


def _require_text_model_ids(models: list[dict[str, Any]]) -> None:
    """Refuse a number as a model ID where it would be read as text."""
    for model in models:
        if isinstance(model.get("model"), (int, float)):
            raise ValueError(f"'model' must be a string, got {model['model']!r}")  # noqa: TRY004


def _load_model_file(path: Path) -> dict[str, Any]:
    """Read an approved file or saved result whose `models` can be walked."""
    data = load_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must be a JSON object")  # noqa: TRY004
    models = data.get("models", [])
    if not isinstance(models, list) or not all(isinstance(m, dict) for m in models):
        raise ValueError(f"{path}: 'models' must be a list of objects")
    return data


_APPROVED_NEEDS_MODEL = "approved configuration requires models as objects with model"


def _load_approved_routes(path: Path) -> dict[str, Any]:
    """Read an approved file whose entries become the models of a run."""
    approved = _load_model_file(path)
    for model in approved.get("models", []):
        if isinstance(model.get("provider"), (list, dict)):
            raise ValueError(f"{path}: 'provider' must be a string")  # noqa: TRY004
        if "model" not in model or isinstance(model["model"], (list, dict)):
            raise ValueError(_APPROVED_NEEDS_MODEL)
    return approved


def _approve_model_main(argv: list[str]) -> None:
    parser = _Parser(
        prog=f"{_display_command()} models approve",
        description="Approve a tested model locally",
    )
    parser.add_argument("model", help="provider:model")
    parser.add_argument("--from", dest="result_path", required=True, type=Path)
    parser.add_argument(
        "--approved", type=Path, default=Path("benchmark.approved.json")
    )
    parser.add_argument("--note")
    args = parser.parse_args(argv)
    provider, separator, model_id = args.model.partition(":")
    if not separator or not provider or not model_id:
        parser.error("model must use provider:model")
    result = _load_model_file(args.result_path)
    if _result_exit_code(result) != 0:
        state = result.get("decision", {}).get("state", "failing")
        parser.error(f"refusing to approve a result with decision state {state}")
    entries = [
        item
        for item in result.get("models", [])
        if item.get("provider") == provider and item.get("model") == model_id
    ]
    if len(entries) > 1:
        names = ", ".join(str(item.get("name", model_id)) for item in entries)
        parser.error(
            f"source result has {len(entries)} entries for {provider}:{model_id} "
            f"({names}); approving one by name is not supported yet, add it to "
            "the approved config by hand"
        )
    match = entries[0] if entries else None
    if match is None:
        parser.error("source result does not contain the requested model")
    if model_failed(match):
        parser.error("refusing to approve a model with API or validation failures")
    approved = (
        _load_model_file(args.approved) if args.approved.exists() else {"models": []}
    )
    models = approved.setdefault("models", [])
    if any(
        item.get("provider") == provider and item.get("model") == model_id
        for item in models
    ):
        parser.error("model is already approved")
    model_keys = (
        "provider",
        "model",
        "name",
        "adapter",
        "base_url",
        "api_key_env",
        "api_version",
        "deployment",
        "deployment_type",
        "max_tokens_parameter",
        "capabilities",
        "supports_temperature",
        *_PRICE_KEYS,
    )
    recorded = {**_configured_settings(match, result.get("source_config")), **match}
    approved_model = {key: recorded[key] for key in model_keys if key in recorded}
    if "base_url" in approved_model:
        try:
            approved_model["base_url"] = restored_base_url(
                match, load_source_config(result.get("source_config_path")), "approving"
            )
        except ValueError as exc:
            parser.error(str(exc))
    models.append(approved_model)
    approvals = approved.setdefault("approvals", [])
    approvals.append(
        {
            "provider": provider,
            "model": model_id,
            "approved_at": datetime.now(timezone.utc).isoformat(),
            "source_result": str(args.result_path),
            **({"note": args.note} if args.note else {}),
        }
    )
    args.approved.parent.mkdir(parents=True, exist_ok=True)
    args.approved.write_text(json.dumps(approved, indent=2) + "\n", encoding="utf-8")
    print(f"Approved {provider}:{model_id} in {args.approved}")


def _catalog_main(argv: list[str]) -> None:
    if not argv or argv[0] in {"-h", "--help"}:
        print(
            f"usage: {_display_command()} catalog {{init,refresh,prepare,probe,test}} ...\n\n"
            "init [DIRECTORY] [--providers PROVIDERS] [--replace]\n"
            "refresh WATCH_CONFIG [watch options]\n"
            "prepare WATCH_CONFIG --against APPROVED --output CONFIG [--replace]\n"
            "probe WATCH_CONFIG [--models LIST] [--ledger PATH]\n"
            "test WATCH_CONFIG --approved APPROVED --output CONFIG [--replace]"
        )
        return
    action, *rest = argv
    if action == "init":
        parser = _Parser(prog=f"{_display_command()} catalog init")
        parser.add_argument(
            "directory", nargs="?", type=Path, default=Path("benchmarks")
        )
        parser.add_argument(
            "--providers",
            help="comma-separated providers to watch; skips the setup question",
        )
        parser.add_argument(
            "--replace",
            action="store_true",
            help="rewrite watch settings but keep approved models, keys, and results",
        )
        args = parser.parse_args(rest)
        sources = {
            "openai": {"provider": "openai", "include": "^gpt-", "limit": 50},
            "anthropic": {"provider": "anthropic", "limit": 30},
            "gemini": {"provider": "gemini", "include": "^gemini-", "limit": 30},
            "xai": {"provider": "xai", "include": "^grok-", "limit": 30},
            "openrouter": {
                "provider": "openrouter",
                "output_modalities": "text",
                "limit": 50,
            },
            "deepseek": {"provider": "deepseek", "include": "^deepseek-", "limit": 30},
            "qwen": {"provider": "qwen", "include": "qwen", "limit": 30},
            "typesafe": {"provider": "typesafe", "include": "^jev-", "limit": 10},
            "moonshot": {"provider": "moonshot", "include": "^kimi-k3", "limit": 20},
            "minimax": {
                "provider": "minimax",
                "include": "^MiniMax-M[34]",
                "limit": 20,
            },
            "mistral": {
                "provider": "mistral",
                "include": "^mistral-large-4",
                "limit": 20,
            },
            "meta": {"provider": "meta", "include": "^muse-", "limit": 20},
            "cohere": {
                "provider": "cohere",
                "include": "^command-a-plus-",
                "limit": 20,
            },
        }
        watch_path = args.directory / "watch.json"
        approved_path = args.directory / "approved.json"
        existing_workspace = watch_path.exists() or approved_path.exists()
        if existing_workspace and not args.replace:
            if args.providers is not None:
                raise ValueError(
                    f"{args.directory} already contains a catalog workspace; "
                    "use --replace to rewrite its watch settings"
                )
            answer = (
                _interactive_input(
                    "A catalog workspace already exists. Rewrite watch settings and keep "
                    "approved models, keys, and results? [y/N]: "
                )
                .strip()
                .casefold()
            )
            if answer not in {"y", "yes"}:
                print(f"Kept existing catalog workspace in {args.directory}")
                return

        provider_answer = args.providers
        if provider_answer is None:
            print("=== Catalog setup ===")
            print("Choose provider catalogues now; this does not make paid requests.")
            provider_answer = _interactive_input(
                f"Providers to include ({', '.join(sources)}, or all) [all]: "
            ).strip()
        if not provider_answer or provider_answer.casefold() == "all":
            names = list(sources)
        else:
            names = [
                name.strip() for name in provider_answer.split(",") if name.strip()
            ]
        unknown = sorted(set(names) - set(sources))
        if unknown:
            parser.error(f"unknown providers: {', '.join(unknown)}")
        _ignore_catalog_workspace(args.directory)
        args.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        watch = {
            "name": "model-catalog-watch",
            "prompt": "Reply with ok.",
            "repetitions": 1,
            "warmups": 0,
            "concurrency": 1,
            "max_requests": 100,
            "max_estimated_cost_usd": 0.05,
            "request": dict(SMOKE_REQUEST),
            "discovery": [sources[name] for name in names],
        }
        write_private_text(
            watch_path, json.dumps(watch, indent=2) + "\n", label="watch.json"
        )
        if not approved_path.exists():
            write_private_text(
                approved_path,
                '{"models": [], "approvals": []}\n',
                label="approved.json",
            )
        env_path = args.directory / ".env.production"
        if not env_path.exists():
            _create_catalog_env_file(env_path)
        (args.directory / "results").mkdir(mode=0o700, exist_ok=True)
        print(
            f"{'Updated' if existing_workspace else 'Created'} catalog workspace in {args.directory}"
        )
        print(f"Next: {_display_command()} catalog refresh {watch_path}")
        return
    if action == "refresh":
        _watch_new_main(rest, prog=f"{_display_command()} catalog refresh")
        return
    if action == "probe":
        parser = _Parser(prog=f"{_display_command()} catalog probe")
        parser.add_argument("config", type=Path)
        parser.add_argument("--models", help="numbers, provider/family, or all")
        parser.add_argument("--ledger", type=Path)
        parser.add_argument(
            "--no-env-file",
            action="store_true",
            help="do not load .env.production next to the config",
        )
        parser.add_argument(
            "--env-file",
            type=Path,
            help="load environment variables from this file instead of .env.production",
        )
        args = parser.parse_args(rest)
        if args.no_env_file and args.env_file:
            parser.error("--no-env-file cannot be combined with --env-file")
        _load_config_env_file(args.config, args)
        config = apply_provider_presets(apply_model_aliases(load_config(args.config)))
        models = capability_ledger.apply_probe_evidence(
            model_catalog.resolve_models(config),
            load_ledger(args.config.parent / ".llm-preflight" / "capabilities.json"),
        )
        ready = [model for model in models if model.get("catalog_type") == "text-ready"]
        candidates = [
            model for model in models if model.get("catalog_type") == "text-candidate"
        ]
        other = len(models) - len(ready) - len(candidates)
        print("=== Catalogue capability review ===")
        print(f"Ready to benchmark: {len(ready)}")
        print(f"Needs one probe: {len(candidates)}")
        print(f"Not a generic text benchmark: {other}")
        if not candidates:
            return
        ledger = (
            args.ledger or args.config.parent / ".llm-preflight" / "capabilities.json"
        )
        if ledger.is_symlink():
            raise ValueError("capability ledger path must not be a symbolic link")
        for index, model in enumerate(candidates, 1):
            print(f"  {index}. {model['provider']}:{model['model']}")
        answer = args.models
        if answer is None:
            answer = _interactive_input(
                "Select text models to probe (numbers/provider/family/all), or Enter to cancel: "
            )
        selected = _select_numbered_models(candidates, answer, default_all=False)
        if not selected:
            print("Cancelled.")
            return
        print(f"This makes {len(selected)} minimal paid compatibility request(s).")
        if _interactive_input("Run probes? [y/N]: ").strip().casefold() not in {
            "y",
            "yes",
        }:
            print("Cancelled.")
            return
        with benchmark_run_lock(ledger.parent):
            for model in selected:
                probe = catalog_probe.probe_model(model, ledger)
                print(f"{model['provider']}:{model['model']} → {probe['outcome']}")
        return
    if action == "test":
        parser = _Parser(prog=f"{_display_command()} catalog test")
        parser.add_argument("config", type=Path)
        parser.add_argument("--approved", type=Path, required=True)
        parser.add_argument("--output", type=Path, required=True)
        parser.add_argument("--replace", action="store_true")
        args = parser.parse_args(rest)
        if args.output.exists() and not args.replace:
            raise ValueError(
                f"{args.output} already exists; use --replace to update it"
            )
        watch_config = apply_provider_presets(
            apply_model_aliases(load_config(args.config))
        )
        approved_config = _load_approved_routes(args.approved)
        if not approved_config.get("models"):
            raise ValueError(f"{args.approved} has no approved models yet")
        config = without_prompt_files(
            build_candidate_config(watch_config, approved_config, [])
        )
        args.output.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote approved-model benchmark config to {args.output}")
        return
    parser = _Parser(prog=f"{_display_command()} catalog {action}")
    parser.add_argument("config", type=Path)
    parser.add_argument("--against", type=Path, required=True)
    if action == "prepare":
        parser.add_argument("--output", type=Path, required=True)
        parser.add_argument(
            "--replace", action="store_true", help="replace an existing candidate plan"
        )
        args = parser.parse_args(rest)
        forwarded = [
            str(args.config),
            "--against",
            str(args.against),
            "--write-config",
            str(args.output),
            "--all-unapproved",
            "--select-candidates",
        ]
        if args.replace:
            forwarded.append("--replace")
        _watch_new_main(forwarded, include_approved=True)
        return
    parser.error("choose refresh or prepare")


_MODELS_USAGE = (
    "approve PROVIDER:MODEL --from RESULT [--approved PATH] [--note TEXT]\n"
    "remove PROVIDER:MODEL [--approved PATH] [--note TEXT]"
)


def _models_main(argv: list[str]) -> None:
    if argv and argv[0] in {"-h", "--help"}:
        print(
            f"usage: {_display_command()} models {{approve,remove}} ...\n\n{_MODELS_USAGE}"
        )
        return
    if argv and argv[0] == "approve":
        _approve_model_main(argv[1:])
        return
    if argv and argv[0] == "remove":
        _remove_model_main(argv[1:])
        return
    _Parser(prog=f"{_display_command()} models").error(
        "models command requires: approve PROVIDER:MODEL --from RESULT, or remove PROVIDER:MODEL"
    )


def _remove_model_main(argv: list[str]) -> None:
    parser = _Parser(
        prog=f"{_display_command()} models remove",
        description="Remove a permanent approved model",
    )
    parser.add_argument("model", help="provider:model")
    parser.add_argument(
        "--approved", type=Path, default=Path("benchmark.approved.json")
    )
    parser.add_argument("--note")
    args = parser.parse_args(argv)
    provider, separator, model_id = args.model.partition(":")
    if not separator or not provider or not model_id:
        parser.error("model must use provider:model")
    approved = _load_model_file(args.approved)
    models = approved.get("models", [])
    matching = [
        model
        for model in models
        if model.get("provider") == provider and model.get("model") == model_id
    ]
    if not matching:
        parser.error("model is not approved")
    answer = (
        _interactive_input(
            f"Remove {provider}:{model_id} from {args.approved}? [y/N]: "
        )
        .strip()
        .casefold()
    )
    if answer not in {"y", "yes"}:
        print("Cancelled.")
        return
    approved["models"] = [model for model in models if model not in matching]
    approved.setdefault("removals", []).append(
        {
            "provider": provider,
            "model": model_id,
            "removed_at": datetime.now(timezone.utc).isoformat(),
            **({"note": args.note} if args.note else {}),
        }
    )
    args.approved.write_text(json.dumps(approved, indent=2) + "\n", encoding="utf-8")
    print(f"Removed {provider}:{model_id} from {args.approved}")


def interactive_promote_models(
    result: dict[str, Any],
    result_path: Path,
    approved_path: Path,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> None:
    if _result_exit_code(result) != 0:
        return
    approved = (
        _load_approved_routes(approved_path)
        if approved_path.exists()
        else {"models": []}
    )
    approved_keys = {
        (item.get("provider", "openai_compatible"), item["model"])
        for item in approved.get("models", [])
    }
    all_models = result.get("models", [])
    candidates = [
        model
        for model in all_models
        if not model_failed(model)
        and (model.get("provider", "openai_compatible"), model["model"])
        not in approved_keys
    ]
    shared = [model for model in candidates if model_name_suffix(model, all_models)]
    passing = [model for model in candidates if model not in shared]
    if shared:
        labels = ", ".join(model_label(model, all_models) for model in shared)
        output_fn(
            f"Not offered (entries share a provider and model): {labels}; "
            f"add one to {approved_path} by hand"
        )
    if not passing:
        return
    output_fn("Passing models available to add to permanent approved tests:")
    for index, model in enumerate(passing, 1):
        output_fn(f"  {index}. {model['provider']}:{model['model']}")
    selected = _select_numbered_models(
        passing,
        input_fn("Add model numbers, or Enter to skip: "),
        default_all=False,
    )
    if not selected:
        return
    names = ", ".join(f"{model['provider']}:{model['model']}" for model in selected)
    if input_fn(f"Add {names} to {approved_path}? [y/N]: ").strip().casefold() not in {
        "y",
        "yes",
    }:
        output_fn("Cancelled.")
        return
    for model in selected:
        _approve_model_main(
            [
                f"{model['provider']}:{model['model']}",
                "--from",
                str(result_path),
                "--approved",
                str(approved_path),
            ]
        )


def _style(text: str, code: str, color: bool) -> str:
    return f"\x1b[{code}m{text}\x1b[0m" if color else text


def _stage_heading(title: str, color_code: str, color: bool) -> str:
    return _style(f"=== {title} ===", f"1;{color_code}", color)


def _clear_screen() -> None:
    print("\x1b[2J\x1b[H", end="")


def _interactive_input(prompt: str, *, json_output: bool = False) -> str:
    # With stdin closed, input() raises RuntimeError instead of ending input.
    if sys.stdin is None:
        raise EOFError
    if json_output:
        print(redact_secrets(prompt), end="", file=sys.stderr, flush=True)
        return input("")
    return input(prompt)


def interactive_selection(
    config: dict[str, Any],
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    color: bool = False,
    clear_fn: Callable[[], None] | None = None,
    selected_models: list[dict[str, Any]] | None = None,
    selected_profile_selector: str | None = None,
    prepare_only: bool = False,
    workflow: bool = False,
    owner_models: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], str | None] | None:
    services = InteractiveServices(
        resolve_models=model_catalog.resolve_models,
        make_plan=dry_run_plan,
        format_plan=_format_dry_run_plan,
        format_contract=_format_contract_check,
        confirm_budget=confirm_interactive_budget,
        selected_numbers=_selected_numbers,
        heading=_stage_heading,
        style=_style,
        write_json=_write_starter_config,
        command=_display_command(),
    )
    return select_interactively(
        config,
        services,
        input_fn=input_fn,
        output_fn=output_fn,
        color=color,
        clear_fn=clear_fn,
        selected_models=selected_models,
        selected_profile_selector=selected_profile_selector,
        prepare_only=prepare_only,
        workflow=workflow,
        owner_models=owner_models,
    )


def _migrate_config(path: Path) -> dict[str, Any]:
    """The candidate file loaded the way `--dry-run` loads it."""
    try:
        config = load_config(path)
        config = apply_provider_presets(
            apply_model_aliases(apply_environment(config, None))
        )
        validate_config_validations(config)
    except (TypeError, AttributeError):
        raise ValueError("candidate config has a value of the wrong type") from None
    return config


def _migrate_plan(path: Path) -> dict[str, Any]:
    """The plan `--dry-run` would print for the candidate file at `path`."""
    config = _migrate_config(path)
    try:
        return dry_run_plan(config, None, today=retirement_data.today_utc())
    except (TypeError, AttributeError):
        raise ValueError("candidate config has a value of the wrong type") from None


def _migrate_smoke(path: Path, args: argparse.Namespace) -> dict[str, Any]:
    """The one paid run: budget, then env file, then the benchmark."""
    config = _migrate_config(path)
    if "prompt" not in config and not selected_profiles(config, None):
        raise ValueError("select a custom prompt before running the benchmark")
    try:
        check_budget(config)
    except (TypeError, AttributeError):
        raise ValueError("candidate config has a value of the wrong type") from None
    if any(model.get("provider") != "mock" for model in config["models"]):
        _load_config_env_file(path, args, config)
    config["_source_config_path"] = str(path.resolve())
    selection = {
        "prompt": None,
        "tests": None,
        "environment": None,
        "migration_check": False,
        "smoke": False,
    }
    try:
        with benchmark_run_lock(args.output_dir):
            result = runner.redact_result(
                runner.run_benchmark(config, selection=selection)
            )
    except (TypeError, AttributeError):
        raise ValueError(
            "candidate config has a value of the wrong type; a provider request "
            "may already have been sent"
        ) from None
    return {"result": result, "path": str(runner.save_result(result, args.output_dir))}


def _migrate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.replace and not args.output:
        parser.error("--replace requires --output")
    reading = args.run or args.verify_approval_receipt
    if reading and not args.output:
        parser.error("--run and --verify-approval-receipt require --output")
    if reading and args.source:
        parser.error("--source cannot be combined with --run or the receipt check")
    if reading and args.replace:
        parser.error("--replace cannot be combined with --run or the receipt check")
    if args.no_env_file and args.env_file:
        parser.error("--no-env-file cannot be combined with --env-file")
    if (args.env_file or args.no_env_file or args.output_dir) and not args.run:
        parser.error("--env-file, --no-env-file and --output-dir require --run")


def _migrate_main(argv: list[str]) -> None:
    parser = _Parser(
        prog="llm-preflight migrate",
        description=(
            "Report which provider-named replacement applies to each retired "
            "model in a config; with --output, write a candidate config of the "
            "replacements; with --run and a recorded approval receipt, run the "
            "bounded smoke on it. Calls no provider without --run"
        ),
    )
    parser.add_argument("config", type=Path, help="benchmark config JSON to inspect")
    parser.add_argument(
        "--output",
        type=Path,
        help="write the candidate config here, in the config's directory",
    )
    parser.add_argument(
        "--replace", action="store_true", help="overwrite an existing --output file"
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="run the smoke on the existing --output once a receipt verifies",
    )
    parser.add_argument(
        "--verify-approval-receipt",
        type=Path,
        help="check this receipt against the existing --output plan",
    )
    parser.add_argument("--output-dir", type=Path, help="result directory for --run")
    parser.add_argument("--env-file", type=Path, help="env file for --run")
    parser.add_argument(
        "--no-env-file", action="store_true", help="load no env file for --run"
    )
    parser.add_argument(
        "--ci", action="store_true", help="exit 1 on fail and 3 on inconclusive"
    )
    parser.add_argument(
        "--source",
        type=Path,
        help=(
            "list the SDK calls under this path that use a replaced model; "
            "defaults to the current directory inside a Git work tree"
        ),
    )
    _add_require_fresh_argument(parser, "with --ci and without --run")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    _add_models_data_argument(parser)
    args = parser.parse_args(argv)
    if args.require_fresh_data and (args.run or not args.ci):
        parser.error("--require-fresh-data needs --ci without --run")
    _migrate_args(parser, args)
    args.output_dir = args.output_dir or Path("results")
    with model_data.applied(_load_models_data(parser, args.models_data)):
        _migrate_report(args)


def _add_require_fresh_argument(parser: argparse.ArgumentParser, when: str) -> None:
    parser.add_argument(
        "--require-fresh-data",
        action="store_true",
        help=f"{when}, fail on stale data instead of warning",
    )


def _add_models_data_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--models-data",
        type=Path,
        help=(
            "model rows that replace bundled ones; defaults to "
            f"{model_data.DEFAULT_OVERLAY.as_posix()} when present"
        ),
    )


def _load_models_data(
    parser: argparse.ArgumentParser, explicit: Path | None
) -> model_data.Overlay | None:
    try:
        return model_data.find_overlay(explicit)
    except ValueError as exc:
        parser.error(str(redact_secrets(str(exc))))


def _in_work_tree(path: Path) -> bool:
    try:
        answer = run_git(path, "rev-parse", "--is-inside-work-tree").stdout
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False
    return answer.strip() == "true"


def _migrate_report(args: argparse.Namespace) -> None:
    source = args.source
    reading = args.run or args.verify_approval_receipt
    if source is None and not reading and _in_work_tree(Path(".")):
        source = Path(".")
    report = build_migrate_report(
        args.config,
        retirement_data.today_utc(),
        output=args.output,
        replace=args.replace,
        plan_for=_migrate_plan,
        run=args.run,
        receipt=args.verify_approval_receipt,
        smoke_for=lambda path: _migrate_smoke(path, args),
        source=source,
        source_hint=True,
    )
    print(
        json.dumps(report, indent=2)
        if args.json
        else format_migrate_report(
            report,
            ci=args.ci,
            run=args.run,
            reading=bool(args.verify_approval_receipt),
            require_fresh=args.require_fresh_data,
        ),
        end="\n" if args.json else "",
    )
    decision = migrate_exit_decision(report, args.run, args.require_fresh_data)
    code = migrate_exit_code(decision, args.ci, args.run)
    if args.ci and args.json and decision != report["decision"]:
        print(f"Warning: {_STALE_WARNING}.", file=sys.stderr)
    if code:
        raise SystemExit(code)


def _draft_contract_main(argv: list[str]) -> None:
    parser = _Parser(
        prog="llm-preflight draft-contract",
        description=(
            "Read the Python models or a JSON Schema file a project already has "
            "and print a draft output contract with the source line of every "
            "rule. The code is read, never imported or run; no provider is "
            "called; nothing is written without --output"
        ),
    )
    parser.add_argument("path", type=Path, help="project directory or Python file")
    parser.add_argument(
        "--target",
        help=(
            "model to draft, as FILE or FILE:NAME relative to PATH, or a "
            "JSON Schema file relative to PATH"
        ),
    )
    parser.add_argument(
        "--responses",
        type=Path,
        help=(
            "a file or folder of recorded model responses to use as pass "
            "fixtures (.jsonl is one response per line)"
        ),
    )
    parser.add_argument("--output", type=Path, help="write the draft config here")
    parser.add_argument(
        "--replace", action="store_true", help="overwrite an existing --output file"
    )
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    if args.replace and not args.output:
        parser.error("--replace requires --output")
    if args.output:
        contract_draft.refuse_output(args.output, args.replace)
    report = contract_draft.build_report(args.path, args.target, args.responses)
    if args.output and report["ok"]:
        contract_draft.write_config(report, args.output, args.replace)
    report["next_commands"] = contract_draft.next_commands(
        report, args.path, args.target, args.responses
    )
    print(
        json.dumps(report, indent=2, ensure_ascii=False)
        if args.json
        else contract_draft.format_report(report),
        end="\n" if args.json else "",
    )
    code = contract_draft.exit_code(report)
    if code:
        raise SystemExit(code)


def _retirement_pr_args(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> None:
    approving = args.approve_comment is not None
    if approving and not (args.approver and args.approval_url):
        parser.error("--approve-comment requires --approver and --approval-url")
    if (args.approver or args.approval_url) and not approving:
        parser.error("--approver and --approval-url require --approve-comment")
    if (args.env_file or args.no_env_file or args.output_dir) and not approving:
        parser.error(
            "--env-file, --no-env-file and --output-dir require --approve-comment"
        )
    if args.no_env_file and args.env_file:
        parser.error("--no-env-file cannot be combined with --env-file")
    if args.allow_dirty and approving:
        parser.error("--allow-dirty cannot be combined with --approve-comment")


def _retirement_pr_main(argv: list[str]) -> None:
    parser = _Parser(
        prog="llm-preflight retirement-pr",
        description=(
            "Replace retiring literal model IDs in a repository with the "
            "provider-named replacement and write a pull request body with a "
            "pass, fail or inconclusive verdict. Calls no provider unless "
            "--approve-comment holds a valid approval whose bounds cover the plan"
        ),
    )
    parser.add_argument(
        "--config", type=Path, help="benchmark config JSON (the contract)"
    )
    parser.add_argument(
        "--source", type=Path, default=Path("."), help="repository to edit"
    )
    parser.add_argument(
        "--body", type=Path, required=True, help="write the PR body here"
    )
    parser.add_argument(
        "--approve-comment",
        type=Path,
        help="file holding the '/llm-preflight approve ...' comment; runs the one paid check",
    )
    parser.add_argument("--approver", help="login of the commenter")
    parser.add_argument("--approval-url", help="https URL of the comment")
    parser.add_argument(
        "--output-dir", type=Path, help="result directory for the paid check"
    )
    parser.add_argument("--env-file", type=Path, help="env file for the paid check")
    parser.add_argument(
        "--no-env-file", action="store_true", help="load no env file for the paid check"
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="edit a source directory that has uncommitted changes",
    )
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)
    _retirement_pr_args(parser, args)
    args.output_dir = args.output_dir or Path("results")
    approval = None
    if args.approve_comment:
        text = args.approve_comment.read_bytes()[: retirement_pr.MAX_COMMENT_BYTES + 1]
        approval = (text.decode("utf-8", "replace"), args.approver, args.approval_url)
    result = retirement_pr.run(
        root=args.source,
        config=args.config,
        today=retirement_data.today_utc(),
        plan_for=_migrate_plan,
        smoke_for=lambda path: _migrate_smoke(path, args),
        approval=approval,
        allow_dirty=args.allow_dirty,
    )
    if result["stage"] != "refused" and result["pr"]:
        args.body.write_text(retirement_pr.build_body(result), encoding="utf-8")
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"Decision: {result['decision']} ({result['reason']}); "
            f"stage {result['stage']}; {len(result['swaps'])} replaced, "
            f"{len(result['skipped'])} skipped, "
            f"{result['paid_requests_made']} provider requests."
        )
    code = retirement_pr.exit_status(result)
    if code:
        raise SystemExit(code)


def _canary_main(argv: list[str]) -> None:
    parser = _Parser(
        prog=f"{_display_command()} canary",
        description="Scheduled contract runs under a standing spend approval",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    approve = commands.add_parser(
        "approve",
        help="record a standing monthly spend approval; sends no request",
    )
    approve.add_argument("config", type=Path, help="the frozen benchmark config")
    approve.add_argument("--approval", type=Path, required=True, help="approval file")
    approve.add_argument(
        "--period-ceiling-usd", type=float, required=True, help="USD per UTC month"
    )
    approve.add_argument(
        "--period-max-requests", type=int, required=True, help="requests per UTC month"
    )
    approve.add_argument("--note", required=True, help="human review note")
    approve.add_argument(
        "--expires-at",
        required=True,
        help="timezone-qualified ISO-8601 expiry, at most 12 months away",
    )
    approve.add_argument("--tests", help="test profiles the scheduled run selects")
    approve.add_argument(
        "--replace", action="store_true", help="replace an existing approval file"
    )
    run = commands.add_parser(
        "run",
        help="run the frozen config and compare its shape with the baseline",
    )
    run.add_argument("config", type=Path, help="the frozen benchmark config")
    run.add_argument("--baseline", type=Path, required=True, help="accepted baseline")
    run.add_argument("--approval", type=Path, help="standing approval (paid routes)")
    run.add_argument("--ledger", type=Path, help="monthly ledger (paid routes)")
    run.add_argument(
        "--start-ledger",
        action="store_true",
        help="create the ledger for this approval; never over an existing file",
    )
    run.add_argument("--tests", help="test profiles to run, as approved")
    run.add_argument("--env-file", type=Path, help="env file with provider keys")
    run.add_argument("--no-env-file", action="store_true", help="load no env file")
    run.add_argument("--output-dir", type=Path, help="result directory")
    run.add_argument(
        "--fingerprint-out", type=Path, help="write this run's fingerprint here"
    )
    run.add_argument("--replace", action="store_true", help="replace the fingerprint")
    run.add_argument("--format", choices=_CANARY_FORMATS, default="text")
    run.add_argument("--ci", action="store_true", help="exit 1 on drift, 3 if unclear")
    accept = commands.add_parser(
        "accept", help="write a fingerprint as the accepted baseline; no request"
    )
    accept.add_argument("fingerprint", type=Path, help="fingerprint from canary run")
    accept.add_argument("--baseline", type=Path, required=True, help="baseline file")
    accept.add_argument(
        "--replace", action="store_true", help="replace an existing baseline"
    )
    compare = commands.add_parser(
        "compare", help="compare two fingerprints offline; exit 0, 1 or 3"
    )
    compare.add_argument("baseline", type=Path)
    compare.add_argument("current", type=Path)
    compare.add_argument("--format", choices=_CANARY_FORMATS, default="text")
    args = parser.parse_args(argv)
    {
        "approve": _canary_approve,
        "run": _canary_run,
        "accept": _canary_accept,
        "compare": _canary_compare,
    }[args.command](args)


_CANARY_FORMATS = ("text", "json", "markdown")


def _canary_fingerprints(
    path: Path, tests_arg: str | None
) -> tuple[dict[str, Any], str | None]:
    """The run's fingerprints and the canonical test selector they were built for."""
    tests = canonical_test_selector(tests_arg) if tests_arg else None
    fingerprints = current_fingerprints(path, {"tests": tests})
    selection = {
        **DEFAULT_SELECTION,
        "tests": tests,
        "repetitions": fingerprints["repetitions"],
    }
    fingerprints["selection_sha256"] = selection_fingerprint(selection)
    return fingerprints, tests


def _canary_approve(args: argparse.Namespace) -> None:
    fingerprints, _tests = _canary_fingerprints(args.config, args.tests)
    config = _migrate_config(args.config)
    require_prompt_selection(config, args.tests or config.get("profiles"))
    now = datetime.now(timezone.utc)
    try:
        plan = dry_run_plan(config, args.tests, today=now.date())
    except (TypeError, AttributeError):
        raise ValueError("config has a value of the wrong type") from None
    print(redact_secrets(_format_dry_run_plan(plan)), end="")
    if plan["budget_limits"]["violations"]:
        raise ValueError(plan["budget_limits"]["violations"][0])
    receipt = create_standing_approval(
        plan,
        fingerprints,
        period_ceiling_usd=args.period_ceiling_usd,
        period_max_requests=args.period_max_requests,
        note=args.note,
        expires_at=args.expires_at,
        now=now,
    )
    write_approval_receipt(
        args.approval, receipt, replace=args.replace, replace_flag="--replace"
    )
    bounds = receipt["bounds"]
    print(
        f"Wrote standing approval {args.approval}: up to "
        f"{bounds['period_max_runs']} run(s) per UTC month, each "
        f"{bounds['possible_requests_per_run']} request(s) and up to "
        f"${bounds['maximum_estimated_cost_usd_per_run']} at worst, until "
        f"{receipt['expires_at']}. No request was sent."
    )


def _canary_load(path: Path, label: str) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError(f"{label} path must not be a symbolic link")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")  # noqa: TRY004
    return value


def _canary_emit(report: dict[str, Any], args: argparse.Namespace, ci: bool) -> None:
    print(redact_secrets(canary.format_report(report, args.format)), end="")
    if ci and canary.EXIT_CODES[report["verdict"]]:
        raise SystemExit(canary.EXIT_CODES[report["verdict"]])


def _canary_refusal(
    config: dict[str, Any],
    args: argparse.Namespace,
    fingerprints: dict[str, Any],
    approval: dict[str, Any] | None,
) -> str | None:
    """Why a paid run may not start, before any request or ledger slot."""
    if approval is None:
        return "no standing approval was given for a paid route"
    plan = dry_run_plan(config, args.tests, today=standing_approval_plan_date(approval))
    verification = verify_standing_approval(approval, plan, fingerprints)
    if not verification["ok"]:
        return f"standing approval {verification['state']}: {verification['reason']}"
    if args.ledger is None:
        return "no ledger was given for a paid route"
    return None


def _canary_run(args: argparse.Namespace) -> None:
    args.output_dir = args.output_dir or Path("results")
    if args.no_env_file and args.env_file:
        raise ValueError("--no-env-file cannot be combined with --env-file")
    fingerprints, tests = _canary_fingerprints(args.config, args.tests)
    contract = canary.contract_of(fingerprints, fingerprints["selection_sha256"])
    baseline = _canary_baseline(args)
    config = _migrate_config(args.config)
    approval = _canary_load_optional(args.approval)
    paid = any(model.get("provider") != "mock" for model in config["models"])
    if args.fingerprint_out and args.fingerprint_out.exists() and not args.replace:
        raise ValueError(
            f"fingerprint already exists: {args.fingerprint_out}; use --replace"
        )
    if "prompt" not in config and not selected_profiles(config, tests):
        raise ValueError("select a custom prompt before running the benchmark")
    check_budget(_budget_config(config, tests))
    reason = _canary_refusal(config, args, fingerprints, approval) if paid else None
    different = canary.incomparable(baseline, contract) if baseline else []
    if reason is None and different:
        reason = "incomparable contract: " + ", ".join(different)
    if reason is None and paid:
        _load_config_env_file(args.config, args, config)
    if reason is not None:
        _canary_emit(canary.blocked_report(reason), args, args.ci)
        return
    # After the refusals, so they stay inconclusive, and before a monthly run.
    if contract_fixtures_declared(config) and not check_contract(config)["ok"]:
        raise ValueError(
            "validation fixtures failed; run --contract-check to inspect the contract"
        )
    config["_source_config_path"] = str(args.config.resolve())
    observer = canary.Observer()
    selection = {
        "prompt": None,
        "tests": tests,
        "environment": None,
        "migration_check": False,
        "smoke": False,
    }
    with benchmark_run_lock(args.output_dir):
        # Only a run that holds the folder lock may use one of the month's runs.
        if paid and approval is not None:
            try:
                reserve_and_write(args.ledger, approval, start=args.start_ledger)
            except ValueError as exc:
                blocked = canary.blocked_report(f"ledger: {exc}")
                _canary_emit(blocked, args, args.ci)
                return
        result = runner.redact_result(
            runner.run_benchmark(
                config, tests, selection=selection, observe_sample=observer
            )
        )
    runner.save_result(result, args.output_dir)
    fingerprint = canary.build_fingerprint(result, observer, contract)
    if args.fingerprint_out:
        write_json_artifact(
            args.fingerprint_out,
            fingerprint,
            label="fingerprint",
            replace=args.replace,
        )
    today = dry_run_plan(config, args.tests, today=retirement_data.today_utc())
    status = {key: today[key] for key in ("pricing_coverage", "retirements")}
    report = (
        canary.compare(baseline, fingerprint)
        if baseline
        else canary.blocked_report(
            "no baseline yet; review the fingerprint, then run `canary accept`"
        )
    )
    report = canary.with_status(report, status)
    _canary_emit(report, args, args.ci)


def _canary_baseline(args: argparse.Namespace) -> dict[str, Any] | None:
    """The accepted baseline, or None for a seeding run that writes a fingerprint."""
    if not args.baseline.exists():
        if not args.fingerprint_out:
            raise ValueError(
                f"baseline not found: {args.baseline}; a seeding run needs "
                "--fingerprint-out"
            )
        return None
    baseline = canary.validate_fingerprint(
        _canary_load(args.baseline, "baseline"), "baseline"
    )
    canary.tolerance_of(baseline)
    return baseline


def _canary_load_optional(path: Path | None) -> dict[str, Any] | None:
    return _canary_load(path, "standing approval") if path else None


def _canary_accept(args: argparse.Namespace) -> None:
    fingerprint = canary.validate_fingerprint(
        _canary_load(args.fingerprint, "fingerprint"), "fingerprint"
    )
    write_json_artifact(
        args.baseline,
        canary.accepted_baseline(fingerprint),
        label="baseline",
        replace=args.replace,
    )
    print(f"Wrote baseline {args.baseline}. No request was sent.")


def _canary_compare(args: argparse.Namespace) -> None:
    report = canary.compare(
        _canary_load(args.baseline, "baseline"),
        _canary_load(args.current, "current fingerprint"),
    )
    _canary_emit(report, args, True)


def _report_main(argv: list[str]) -> None:
    parser = _Parser(
        prog=f"{_display_command()} report",
        description="Render a safe offline report from saved result JSON",
    )
    parser.add_argument("result", type=Path, help="saved schema-version-1 result JSON")
    parser.add_argument(
        "--format",
        choices=("html", "markdown", "svg"),
        default="html",
        help=(
            "offline HTML report, compact GitHub-flavored Markdown summary, "
            "or self-contained SVG card"
        ),
    )
    parser.add_argument(
        "--record",
        type=Path,
        help="with --format svg: this result's preflight record, for its valid-until date",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="write to this path instead of standard output",
    )
    args = parser.parse_args(argv)
    if args.record and args.format != "svg":
        parser.error("--record needs --format svg")
    if args.output and args.output.exists():
        for source in (args.result, args.record):
            # samefile also catches another spelling, a symlink or a hard link.
            if source and source.exists() and args.output.samefile(source):
                parser.error(
                    f"{args.output} is an input file; refusing to overwrite it"
                )
    payload = load_json(args.result)
    if args.format == "svg":
        today = retirement_data.today_utc()
        record = _card_record(args.result, args.record, today) if args.record else None
        rendered = render_card_svg(payload, today=today, record=record)
    elif args.format == "html":
        rendered = render_report_html(payload)
    else:
        rendered = render_job_summary(payload)
    if args.output:
        if args.output.is_symlink():
            parser.error(
                f"{args.output} is a symbolic link; refusing to write through it"
            )
        args.output.write_text(rendered, encoding="utf-8")
        print(f"Saved {args.format} report to {args.output}")
    else:
        sys.stdout.write(rendered)


def _card_record(result_path: Path, record_path: Path, today: date) -> dict[str, Any]:
    """The verifier's report for an intact record of exactly this result.

    A card never shows a record that fails verification or attests other bytes.
    A record is untrusted input, so a refusal escapes what it quotes from it.
    """
    record = load_record(record_path)
    report = verify_record(record, record_path, today)
    if not report["integrity"]["ok"]:
        raise ValueError(
            printable(
                f"{record_path} fails its integrity check: "
                f"{report['integrity']['problems'][0]}; run "
                f"{_display_command()} verify {shlex.quote(str(record_path))}"
            )
        )
    attested = next(
        subject["digest"]["sha256"]
        for subject in record["subject"]
        if subject["annotations"]["role"] == "result"
    )
    if hashlib.sha256(result_path.read_bytes()).hexdigest() != attested:
        raise ValueError(
            printable(
                f"{record_path} does not attest {result_path}: "
                "its result digest differs"
            )
        )
    return report


def _max_age_days(value: str) -> int:
    days = int(value)
    if not 1 <= days <= 3650:
        raise argparse.ArgumentTypeError("must be a whole number of days, 1 to 3650")
    return days


def _attest_main(argv: list[str]) -> None:
    parser = _Parser(
        prog=f"{_display_command()} attest",
        description=(
            "Write a portable in-toto record of a saved result; it proves the "
            "check ran and never upgrades its decision"
        ),
    )
    parser.add_argument("result", type=Path, help="saved schema-version-1 result JSON")
    parser.add_argument(
        "--config",
        type=Path,
        help="benchmark config the result ran (default: its recorded source_config_path)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="record path (default: RESULT with the .preflight.json suffix)",
    )
    parser.add_argument(
        "--force", action="store_true", help="replace an existing record"
    )
    parser.add_argument("--json", action="store_true", help="print path and record")
    args = parser.parse_args(argv)
    output = args.output or default_record_path(args.result)
    if output.exists() and not args.force:
        raise ValueError(f"{output} already exists; refusing to overwrite it")
    record, local_reason = attest_result(
        args.result,
        config_path=args.config,
        environ=os.environ,
        today=retirement_data.today_utc(),
    )
    _write_starter_config(output, record, force=args.force)
    if args.json:
        print(
            json.dumps(
                {"path": str(output), "record": record, "origin_reason": local_reason},
                indent=2,
            )
        )
        return
    origin = (
        f"local — {local_reason}; the gate does not accept it"
        if local_reason
        else f"GitHub Actions {record['predicate']['url']}"
    )
    print(f"Saved preflight record to {output}")
    print(f"Result: {record['predicate']['result']} · origin: {origin}")


def _format_verify(report: dict[str, Any], exit_code: int) -> str:
    integrity = report["integrity"]
    freshness = report["freshness"]
    result = report["result"] or "unknown result"
    state = "intact" if integrity["ok"] else "broken"
    lines = [
        f"Verify: integrity {state}; freshness {freshness['state']}.",
        f"Record:    {report['record']} ({result})",
    ]
    lines.append(f"Integrity: {'intact' if integrity['ok'] else 'broken'}")
    lines.extend(f"           - {problem}" for problem in integrity["problems"])
    subject_states = {
        "matches": "matches",
        "differs": "changed since the check",
        "absent": "not present, not checked",
    }
    for subject in integrity["subjects"]:
        lines.append(
            f"Subject:   {subject['role']} {subject['name']}: "
            f"{subject_states[subject['state']]}"
        )
    lines.extend(f"Route:     {describe_route(route)}" for route in report["routes"])
    if freshness["state"] == "unknown":
        lines.append("Freshness: unknown — the record has no valid checkedAt")
    else:
        age = freshness["age_days"]
        lines.append(
            f"Freshness: {freshness['state']} — checked {freshness['checked_at'][:10]}, "
            f"{age} day{'' if age == 1 else 's'} ago; fresh until "
            f"{freshness['valid_until']} (limit {freshness['max_age_days']} days)"
        )
    for route in freshness["retired_routes"]:
        retired = (
            f"retired on {route['retirement_date']}"
            if route["retirement_date"]
            else "listed as retired"
        )
        lines.append(f"           - {route['provider']}:{route['model']} {retired}")
    origin = (
        f"GitHub Actions {report['url']}"
        if report["origin"] == "github-actions"
        else "local, no CI run identity"
        if report["origin"] == "local"
        else "unknown"
    )
    lines.append(f"Origin:    {origin}")
    if report["origin"] == "local":
        lines.append("Repository: none — a local record")
    elif report["repository"] is not None:
        lines.append(f"Repository: {report['repository']} on {report['server_url']}")
    lines.append(
        f"Snapshot:  retirement snapshot {report['retirement_snapshot']} (this verifier)"
    )
    lines.append(f"Signature: {report['signature']}")
    lines.append(f"Exit {exit_code}.")
    return "\n".join(printable(line) for line in lines) + "\n"


def _verify_exit_code(report: dict[str, Any]) -> int:
    if not report["integrity"]["ok"]:
        return 1
    return 0 if report["freshness"]["state"] == "fresh" else 3


def _verify_main(argv: list[str]) -> None:
    parser = _Parser(
        prog=f"{_display_command()} verify",
        description=(
            "Report a preflight record's integrity and freshness separately; "
            "signatures are not checked here (use gh attestation verify)"
        ),
    )
    parser.add_argument("record", type=Path, help="record written by attest")
    parser.add_argument(
        "--max-age-days",
        type=_max_age_days,
        default=DEFAULT_MAX_AGE_DAYS,
        help="days a record stays fresh after its run",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = verify_record(
        load_record(args.record),
        args.record,
        retirement_data.today_utc(),
        args.max_age_days,
    )
    exit_code = _verify_exit_code(report)
    print(
        json.dumps(report, indent=2)
        if args.json
        else _format_verify(report, exit_code),
        end="\n" if args.json else "",
    )
    if exit_code:
        raise SystemExit(exit_code)


# Bandit B105 misreads the "pass" key as a hard-coded password; without the
# suppression, `make audit` fails.
_GATE_EXIT_CODES = {"pass": 0, "blocked": 1, "undecided": 3}  # nosec B105
_GATE_HEADLINES = {
    "pass": "pass — a fresh passing preflight matches this contract.",  # nosec B105
    "blocked": "blocked — no fresh passing preflight for this contract.",
    "undecided": "cannot decide — an input is missing or could not be read.",
}


def _format_gate(report: dict[str, Any]) -> str:
    lines = [
        f"Gate: {_GATE_HEADLINES[report['decision']]}",
        f"Why:  {report['why']}",
    ]
    for number, step in enumerate(report["next"], 1):
        lines.append(f"{'Next: ' if number == 1 else '      '}{number}. {step}")
    lines.append(f"Exit {_GATE_EXIT_CODES[report['decision']]}.")
    return "\n".join(printable(line) for line in lines) + "\n"


def _gate_main(argv: list[str]) -> None:
    parser = _Parser(
        prog=f"{_display_command()} gate",
        description=(
            "Decide offline whether this tree has a fresh passing preflight: "
            "exit 0 pass, 1 blocked, 3 cannot decide"
        ),
    )
    parser.add_argument(
        "config",
        type=Path,
        nargs="?",
        default=Path("benchmark.json"),
        help="benchmark JSON configuration (default: benchmark.json)",
    )
    parser.add_argument(
        "--records",
        type=Path,
        nargs="+",
        required=True,
        metavar="PATH",
        help="record files or directories searched for *.preflight.json",
    )
    parser.add_argument(
        "--max-age-days",
        type=_max_age_days,
        default=DEFAULT_MAX_AGE_DAYS,
        help="days a record stays fresh after its run",
    )
    parser.add_argument(
        "--repository",
        metavar="OWNER/NAME",
        help=(
            "repository whose records count (default: GITHUB_REPOSITORY in CI); "
            "without either, or when they differ, the gate cannot decide"
        ),
    )
    selection = parser.add_argument_group(
        "selection",
        "the run flags CI passes; a record counts only if it ran the same ones "
        "(default: a default run)",
    )
    selection.add_argument(
        "--env", dest="environment_name", help="named config environment"
    )
    selection.add_argument(
        "--smoke", action="store_true", help="one repetition per prompt"
    )
    selection.add_argument("--prompt", dest="prompt_name", help="custom prompt")
    selection.add_argument("--tests", help="comma-separated built-in or custom tests")
    selection.add_argument("--profiles", help="compatibility alias for --tests")
    selection.add_argument(
        "--migration-check", action="store_true", help="the quick migration check"
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.profiles is not None:
        _removal_notice("--profiles", "--tests")
    if args.profiles and args.tests:
        parser.error("--profiles cannot be combined with --tests")
    tests = args.tests or args.profiles
    if args.migration_check and (tests or args.prompt_name):
        parser.error("--migration-check cannot be combined with --tests or --prompt")
    if tests and args.prompt_name:
        parser.error("--tests cannot be combined with --prompt")
    report = gate(
        args.config,
        args.records,
        retirement_data.today_utc(),
        args.max_age_days,
        selection={
            "prompt": args.prompt_name,
            "tests": canonical_test_selector(tests) if tests else None,
            "environment": args.environment_name,
            "migrationCheck": args.migration_check,
            "smoke": args.smoke,
        },
        repository=args.repository,
        environ=os.environ,
    )
    print(
        json.dumps(report, indent=2) if args.json else _format_gate(report),
        end="\n" if args.json else "",
    )
    if exit_code := _GATE_EXIT_CODES[report["decision"]]:
        raise SystemExit(exit_code)


_SUBCOMMANDS_EPILOG = """subcommands (run `<subcommand> --help` for its options):
  init            write a starter benchmark config
  catalog         watch provider catalogs, prepare and test candidate plans
  models          approve or remove permanent approved models
  migrate         plan a model migration
  report          render a saved result
  attest          write a portable in-toto record of a saved result
  verify          verify a saved result or attestation
  gate            decide whether a change may ship
  canary          approve, run and compare canary checks
  draft-contract  draft a response contract from application code
  retirement-pr   prepare a model-retirement pull request
  pricing-refresh refresh catalog prices
  mcp             run the local MCP server (--workspace DIR)
"""


def _may_exit_before_parsing(arg: str) -> bool:
    """An argument the benchmark parser may read as `--help`, `-h` or `--version`."""
    if arg == "-h":
        return True
    return (
        len(arg) > 2
        and arg.startswith("--")
        and any(flag.startswith(arg) for flag in ("--help", "--version"))
    )


def _starts_mcp_server(argv: list[str]) -> bool:
    """Whether `mcp` is this subcommand and not a config path.

    `--workspace` is rejected by the benchmark parser, so `mcp` starts the
    server only then; a flag that exits 0 before that rejection, abbreviations
    included, keeps winning.
    """
    rest = argv[2:]
    if len(argv) < 2 or argv[1] != "mcp" or any(map(_may_exit_before_parsing, rest)):
        return False
    return any(arg == "--workspace" or arg.startswith("--workspace=") for arg in rest)


def _changed_since_models(parser: argparse.ArgumentParser, previous: Any) -> list:
    """Return the models of a prior catalog: a list or ``{"models": [...]}``."""
    models = previous.get("models") if isinstance(previous, dict) else previous
    if not isinstance(models, list) or not all(
        isinstance(model, dict)
        and isinstance(model.get("model"), str)
        and isinstance(model.get("provider", ""), str)
        for model in models
    ):
        parser.error(
            "--changed-since expects a catalog JSON: a list of models "
            'or {"models": [...]}, each with a "model" name'
        )
    return models


def _prompt_unanswered(exc: BaseException, cancelled: str, hint: str) -> NoReturn:
    """End a command whose prompt got no answer.

    Input that ends with no terminal attached is a usage error (exit 2) that
    `hint` resolves; Ctrl-C, or Ctrl-D in a terminal, is a person cancelling.
    """
    terminal = sys.stdin is not None and not sys.stdin.closed and sys.stdin.isatty()
    if isinstance(exc, EOFError) and not terminal:
        print(
            f"{_display_command()}: error: input ended and stdin is not a "
            f"terminal; {hint}",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    print(cancelled, file=sys.stderr)
    raise SystemExit(130) from None


_NO_ARTIFACTS = "Benchmark cancelled; no artifacts saved."
_IN_A_TERMINAL = "run it in a terminal"


def main() -> None:
    if _starts_mcp_server(sys.argv):
        from llm_preflight import mcp

        mcp.main(sys.argv[2:], prog=f"{_display_command()} mcp")
        return
    if sys.argv[1:2] == ["mcp"] and {"-h", "--help"} & set(sys.argv[2:]):
        from llm_preflight import mcp

        mcp.main(["--help"], prog=f"{_display_command()} mcp")
    if len(sys.argv) > 1 and sys.argv[1] == "attest":
        try:
            _attest_main(sys.argv[2:])
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        return
    if len(sys.argv) > 1 and sys.argv[1] == "verify":
        try:
            _verify_main(sys.argv[2:])
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        return
    if len(sys.argv) > 1 and sys.argv[1] == "gate":
        try:
            _gate_main(sys.argv[2:])
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        return
    if len(sys.argv) > 1 and sys.argv[1] == "canary":
        try:
            _canary_main(sys.argv[2:])
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        return
    if len(sys.argv) > 1 and sys.argv[1] == "report":
        try:
            _report_main(sys.argv[2:])
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        return
    if len(sys.argv) > 1 and sys.argv[1] == "pricing-refresh":
        try:
            _pricing_refresh_main(sys.argv[2:])
        except (KeyboardInterrupt, EOFError):
            print("Pricing refresh cancelled; no files changed.", file=sys.stderr)
            raise SystemExit(130) from None
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        return
    if len(sys.argv) > 1 and sys.argv[1] == "init":
        try:
            _init_main(sys.argv[2:])
        except (KeyboardInterrupt, EOFError) as exc:
            _prompt_unanswered(
                exc,
                "Setup cancelled; no artifacts saved.",
                "pass --provider, --model and --api-key-env to "
                "init --template provider without --interactive",
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        return
    if len(sys.argv) > 1 and sys.argv[1] == "catalog":
        try:
            _catalog_main(sys.argv[2:])
        except (KeyboardInterrupt, EOFError) as exc:
            if sys.argv[2:3] == ["init"]:
                _prompt_unanswered(
                    exc,
                    "Catalog setup cancelled; no files changed.",
                    "pass --providers LIST (or all), adding --replace for an "
                    "existing workspace",
                )
            _prompt_unanswered(exc, _NO_ARTIFACTS, _IN_A_TERMINAL)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        return
    if len(sys.argv) > 1 and sys.argv[1] == "models":
        try:
            _models_main(sys.argv[2:])
        except (KeyboardInterrupt, EOFError) as exc:
            _prompt_unanswered(exc, _NO_ARTIFACTS, _IN_A_TERMINAL)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        return
    if len(sys.argv) > 1 and sys.argv[1] == "migrate":
        try:
            _migrate_main(sys.argv[2:])
        except (KeyboardInterrupt, EOFError):
            print("Benchmark cancelled; no artifacts saved.", file=sys.stderr)
            raise SystemExit(130) from None
        except (OSError, ValueError, RecursionError) as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        return
    if len(sys.argv) > 1 and sys.argv[1] == "draft-contract":
        try:
            _draft_contract_main(sys.argv[2:])
        except (KeyboardInterrupt, EOFError):
            print("Benchmark cancelled; no artifacts saved.", file=sys.stderr)
            raise SystemExit(130) from None
        except (OSError, ValueError, RecursionError) as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        return
    if len(sys.argv) > 1 and sys.argv[1] == "retirement-pr":
        try:
            _retirement_pr_main(sys.argv[2:])
        except (KeyboardInterrupt, EOFError):
            print("Benchmark cancelled; no artifacts saved.", file=sys.stderr)
            raise SystemExit(130) from None
        except (OSError, ValueError, RecursionError) as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        return
    if len(sys.argv) > 1 and sys.argv[1] == "watch-new":
        _removal_notice("watch-new", f"{_display_command()} catalog refresh")
        try:
            _watch_new_main(sys.argv[2:], prog=f"{_display_command()} watch-new")
        except (KeyboardInterrupt, EOFError) as exc:
            _prompt_unanswered(exc, _NO_ARTIFACTS, _IN_A_TERMINAL)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        return
    if len(sys.argv) > 1 and sys.argv[1] == "approve-model":
        _removal_notice("approve-model", f"{_display_command()} models approve")
        try:
            _approve_model_main(sys.argv[2:])
        except (KeyboardInterrupt, EOFError):
            print("Benchmark cancelled; no artifacts saved.", file=sys.stderr)
            raise SystemExit(130) from None
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None
        return
    parser = _Parser(
        description=(
            "Local, cross-provider preflight for a model change: validate output, "
            "latency, usage, and estimated cost before production."
        ),
        epilog=_SUBCOMMANDS_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "config", type=Path, nargs="?", help="benchmark JSON configuration"
    )
    parser.add_argument("--output-dir", type=Path, default=Path("results"))
    parser.add_argument(
        "--no-save",
        action="store_true",
        help="print results without writing result artifacts",
    )
    parser.add_argument("--json", action="store_true", help="print full JSON result")
    parser.add_argument(
        "--env", dest="environment_name", help="apply a named config environment"
    )
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="run a reduced live benchmark: one repetition, no warmups; preview with --dry-run first",
    )
    parser.add_argument(
        "--migration-check",
        action="store_true",
        help="run the fast three-case response-contract preflight",
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="validate config, keys, and model resolution",
    )
    parser.add_argument(
        "--pricing-check",
        action="store_true",
        help="check pricing freshness and unknown prices without benchmarking",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        help="compare this run with a previous result; --json embeds baseline_diff",
    )
    parser.add_argument(
        "--ci",
        action="store_true",
        help=(
            "non-zero exit for baseline regressions and, with --audit-source, "
            "--doctor or --dry-run, for retirement verdicts (1 retired, 3 retiring)"
        ),
    )
    _add_require_fresh_argument(
        parser, "with --pricing-check, or --ci on an audit, doctor or dry run"
    )
    parser.add_argument(
        "--matrix", action="store_true", help="print model-by-profile quality matrix"
    )
    parser.add_argument("--quick", help="run an ad hoc prompt without a config file")
    parser.add_argument(
        "--init",
        nargs="?",
        const=Path("benchmark.json"),
        type=Path,
        help="create a no-key mock benchmark configuration",
    )
    parser.add_argument(
        "--models",
        help="comma-separated provider:model list for --quick; unprefixed IDs are OpenAI only",
    )
    parser.add_argument("--diff", nargs=2, type=Path, metavar=("BASELINE", "CURRENT"))
    parser.add_argument(
        "--replay",
        type=Path,
        help="re-run the saved source config and load its adjacent environment file",
    )
    parser.add_argument(
        "--trust-result-routes",
        action="store_true",
        help="with --replay, send keys to any route the result names; "
        "treat the file as trusted input, like a config",
    )
    parser.add_argument(
        "--changed-since",
        type=Path,
        help="run only models not present in a catalog JSON",
    )
    parser.add_argument(
        "--catalog",
        action="store_true",
        help="discover and print selected models without benchmarking them",
    )
    parser.add_argument(
        "--audit-source",
        type=Path,
        help="statically audit literal model IDs in a repository without provider requests",
    )
    parser.add_argument(
        "--to",
        metavar="MODEL",
        help="with --audit-source, judge every call of MODEL's provider against MODEL",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="with --audit-source, print every model and location instead of the first ones",
    )
    parser.add_argument(
        "--fail-on-call-sites",
        action="store_true",
        help="with --audit-source --ci, exit 1 when a call still breaks after the swap",
    )
    parser.add_argument(
        "--change-plan",
        nargs="?",
        const="HEAD",
        metavar="REF",
        help="inspect local Git changes since REF (default HEAD) and recommend no-spend checks",
    )
    parser.add_argument(
        "--contract-check",
        action="store_true",
        help="run response fixtures and canonical tool-schema checks without provider requests",
    )
    parser.add_argument(
        "--tests",
        dest="tests",
        help="alias for --profiles; comma-separated built-in/custom tests; agent-smoke is the recommended suite",
    )
    parser.add_argument(
        "--profiles",
        help="compatibility alias for --tests",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="safe preview: print resolved models, tests, request count, and cost without generation",
    )
    parser.add_argument(
        "--approval-receipt",
        type=Path,
        help="write an expiring, non-authorizing local receipt for this dry-run plan",
    )
    parser.add_argument(
        "--approval-note",
        help="human review note required when writing an approval receipt",
    )
    parser.add_argument(
        "--approval-expires-at",
        help="timezone-qualified ISO-8601 expiry required when writing an approval receipt",
    )
    parser.add_argument(
        "--replace-approval-receipt",
        action="store_true",
        help="replace an existing receipt only with --approval-receipt",
    )
    parser.add_argument(
        "--verify-approval-receipt",
        type=Path,
        help="verify one local receipt against this dry-run plan; never authorizes a run",
    )
    parser.add_argument(
        "--no-env-file",
        action="store_true",
        help="do not load .env.production next to the config",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        help="load environment variables from this file instead of .env.production",
    )
    parser.add_argument(
        "--stop-on",
        choices=STOP_ON_MODES,
        help="stop after the first model with this failure type",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="compatibility alias for --stop-on any-fail",
    )
    parser.add_argument(
        "--prompt",
        dest="prompt_name",
        help="run one named custom prompt from the config",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="guided paid-run selector with a separate cost confirmation",
    )
    parser.add_argument(
        "--approve-to",
        type=Path,
        help="after an interactive saved run, offer passing models for approval here",
    )
    _add_models_data_argument(parser)
    args = parser.parse_args()
    for old, given, use in (
        ("--init", args.init is not None, f"{_display_command()} init"),
        ("--fail-fast", args.fail_fast, "--stop-on any-fail"),
        ("--profiles", args.profiles is not None, "--tests"),
    ):
        if given:
            _removal_notice(old, use)
    # --init and --diff read no model facts, so a broken overlay cannot stop them.
    reads_models = args.init is None and not args.diff
    overlay = _load_models_data(parser, args.models_data) if reads_models else None
    with model_data.applied(overlay):
        _run_main(parser, args)


_LIMIT_KEYS = ("max_requests", "max_estimated_cost_usd", "require_current_pricing")


def _quick_limits(path: Path) -> dict[str, Any]:
    """The spend limits of a config given with `--quick`, and those its
    environments set. Nothing else in the config applies to a quick run."""

    def limits(settings: Any) -> Any:
        if not isinstance(settings, dict):
            return settings  # `apply_environment` refuses it
        return {key: settings[key] for key in _LIMIT_KEYS if key in settings}

    config = load_config(path)
    environments = config.get("environments", {})
    if isinstance(environments, dict):
        environments = {name: limits(value) for name, value in environments.items()}
    return {**limits(config), "environments": environments}


def _require_fresh_has_effect(args: argparse.Namespace) -> bool:
    """Whether the mode that will run reads `--require-fresh-data`.

    The order follows `_run_main`: the first mode that matches is the one.
    """
    if args.init is not None or args.diff:
        return False
    if args.audit_source:
        return bool(args.ci)
    if args.contract_check or args.change_plan:
        return False
    if args.doctor:
        return bool(args.ci)
    if args.pricing_check:
        return True
    return bool(args.ci and args.dry_run and not args.catalog)


def _run_main(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    path: Path | None = None
    environment: dict[str, Any] | None = None
    deferred_env_path: Path | None = None
    try:
        if args.require_fresh_data and not _require_fresh_has_effect(args):
            parser.error(
                "--require-fresh-data needs --pricing-check, or --ci with "
                "--audit-source, --doctor or --dry-run"
            )
        if args.to is not None and not args.audit_source:
            parser.error("--to requires --audit-source")
        if args.all and not args.audit_source:
            parser.error("--all requires --audit-source")
        if args.fail_on_call_sites and not (args.audit_source and args.ci):
            parser.error("--fail-on-call-sites requires --audit-source and --ci")
        if args.trust_result_routes and not args.replay:
            parser.error("--trust-result-routes requires --replay")
        if args.init is not None:
            if args.audit_source:
                parser.error("--init cannot be combined with --audit-source")
            if args.config is not None:
                parser.error("--init cannot be combined with a benchmark configuration")
            _write_starter_config(args.init)
            command = _display_command()
            print(f"Created {args.init}")
            print(f"Run the no-key demo: {command} {args.init} --no-save")
            print(f"Explore interactively: {command} {args.init} --interactive")
            return
        if args.no_env_file and args.env_file:
            parser.error("--no-env-file cannot be combined with --env-file")
        if args.change_plan and (args.quick or args.replay):
            parser.error(
                "--change-plan requires a benchmark configuration, not --quick or --replay"
            )
        if args.approval_receipt and args.verify_approval_receipt:
            parser.error(
                "--approval-receipt cannot be combined with --verify-approval-receipt"
            )
        if args.approval_receipt and not args.dry_run:
            parser.error("--approval-receipt requires --dry-run")
        if args.verify_approval_receipt and not args.dry_run:
            parser.error("--verify-approval-receipt requires --dry-run")
        if args.approval_receipt and (
            not args.approval_note or not args.approval_expires_at
        ):
            parser.error(
                "--approval-receipt requires --approval-note and --approval-expires-at"
            )
        if (
            args.approval_note or args.approval_expires_at
        ) and not args.approval_receipt:
            parser.error(
                "--approval-note and --approval-expires-at require --approval-receipt"
            )
        if args.replace_approval_receipt and not args.approval_receipt:
            parser.error("--replace-approval-receipt requires --approval-receipt")
        baseline_result = (
            load_saved_result(args.baseline, "--baseline") if args.baseline else None
        )
        if args.diff:
            diff = features.compare_results(
                load_saved_result(args.diff[0], "--diff BASELINE"),
                load_saved_result(args.diff[1], "--diff CURRENT"),
            )
            print(json.dumps(diff, indent=2) if args.json else _format_diff(diff))
            if args.ci and not diff["ok"]:
                raise SystemExit(1)
            return
        if args.audit_source:
            audit, calls = scan_source(
                args.audit_source, today=retirement_data.today_utc(), to=args.to
            )
            print(
                json.dumps(audit, indent=2)
                if args.json
                else _format_audit_source(
                    audit,
                    show_all=args.all,
                    ci=args.ci,
                    require_fresh=args.require_fresh_data,
                    fail_on_call_sites=args.fail_on_call_sites,
                    calls=calls,
                ),
                end="\n" if args.json else "",
            )
            exits_on = _audit_exits_on(audit, args.require_fresh_data)
            if args.ci and args.json and exits_on != audit["decision"]:
                breaks = audit["call_summary"]["still_breaks"]
                outranked = args.fail_on_call_sites and breaks
                warning = _STALE_NOTE if outranked else _STALE_WARNING
                print(f"Warning: {warning}.", file=sys.stderr)
            code = _audit_exit_code(
                audit, args.fail_on_call_sites, args.require_fresh_data
            )
            if args.ci and code:
                raise SystemExit(code)
            return
        if args.migration_check and args.quick:
            parser.error("--migration-check requires a benchmark configuration")
        if args.quick:
            if not args.models:
                parser.error("--quick requires --models")
            if not args.interactive:
                _load_quick_env_file(args)
            quick_models = _models_from_cli(args.models)
            if args.dry_run:
                _check_quick_providers(quick_models)
            config = {
                **(_quick_limits(args.config) if args.config else {}),
                "name": "quick",
                "prompt": args.quick,
                "models": quick_models,
                "repetitions": 1,
                "warmups": 0,
            }
        elif args.replay:
            replay_result = load_saved_result(args.replay, "--replay", replay=True)
            source_config_path = replay_result.get("source_config_path")
            load_source = (
                load_source_config if args.trust_result_routes else load_replay_source
            )
            try:
                validate_config_shape(replay_result.get("source_config", {}))
                source = load_source(source_config_path)
                config = replay_config(
                    replay_result,
                    source,
                    trust_routes=args.trust_result_routes,
                )
            except ValueError as exc:
                parser.error(str(exc))
            if config.get("request", {}).get("input_images"):
                if not source_config_path or (
                    not args.trust_result_routes and is_network_path(source_config_path)
                ):
                    parser.error(
                        "--replay with input_images requires the recorded source config path"
                    )
                config["_config_dir"] = str(Path(source_config_path).parent.resolve())
            # An env file can redirect traffic, so a result alone never picks one.
            replay_env_path = None
            if source is not None:
                replay_env_path = Path(str(source_config_path))
            elif args.trust_result_routes or args.env_file:
                replay_env_path = Path(source_config_path or args.replay)
            deferred_env_path = replay_env_path
        else:
            if args.config is None:
                if args.change_plan and Path(args.change_plan).is_file():
                    parser.error(
                        f"--change-plan takes an optional REF, so it read "
                        f"{args.change_plan} as the REF; put the config first "
                        "or write --change-plan=REF"
                    )
                if args.change_plan:
                    parser.error(
                        "--change-plan needs a benchmark config: "
                        "llm-preflight CONFIG --change-plan [REF]"
                    )
                parser.error(
                    "config is required unless --quick, --diff, or --replay is used"
                )
            if args.interactive or not (args.contract_check or args.change_plan):
                deferred_env_path = args.config
            config = load_config(args.config)
            config["_source_config_path"] = str(args.config.resolve())
        config = apply_environment(config, args.environment_name)
        config = apply_model_aliases(config)
        config = apply_provider_presets(config)
        validate_config_validations(config)
        # After the `--env` overlay, which may name its own `env_file`. Interactive
        # runs wait for the selection unless discovery or the doctor needs keys.
        if deferred_env_path is not None and (
            not args.interactive or config.get("discovery") or args.doctor
        ):
            environment = _load_config_env_file(deferred_env_path, args, config)
            deferred_env_path = None
        if args.change_plan:
            change_plan = git_change_plan(Path.cwd(), args.change_plan)
            change_payload = {
                "change_plan": change_plan,
                "recommended_commands": _change_plan_commands(
                    config, args.config, args.environment_name
                ),
            }
            if args.json:
                print(json.dumps(change_payload, indent=2))
            else:
                print(
                    f"Changed files: {len(change_plan['changed_files'])}; "
                    f"preflight signals: {len(change_plan['triggers'])}."
                )
                if change_plan["plan_incomplete"]:
                    print(unreadable_note(change_plan["files_unreadable"]))
                    for unreadable_path in change_plan["unreadable_files"]:
                        print(f"    {printable(unreadable_path)}")
                for command in change_payload["recommended_commands"]:
                    print(command)
            return
        if args.profiles and args.tests:
            parser.error("--profiles cannot be combined with --tests")
        if args.migration_check and (args.profiles or args.tests or args.prompt_name):
            parser.error(
                "--migration-check cannot be combined with --profiles, --tests, or --prompt"
            )
        if args.profiles and args.prompt_name:
            parser.error("--profiles cannot be combined with --prompt")
        if args.tests and args.prompt_name:
            parser.error("--tests cannot be combined with --prompt")
        if args.contract_check and (
            args.profiles or args.tests or args.migration_check
        ):
            parser.error(
                "--contract-check cannot be combined with --profiles, --tests, or --migration-check"
            )
        if args.interactive and (
            args.catalog
            or args.profiles
            or args.tests
            or args.prompt_name
            or args.migration_check
        ):
            parser.error(
                "--interactive cannot be combined with --catalog, --profiles, "
                "--tests, --prompt, or --migration-check"
            )
        if args.approve_to and not args.interactive:
            parser.error("--approve-to requires --interactive")
        if args.approve_to and args.no_save:
            parser.error("--approve-to cannot be combined with --no-save")
        if args.smoke:
            config = apply_smoke_mode(config)
            config.setdefault("save_responses", "failures")
        if args.migration_check:
            config = apply_migration_check(config)
            config.setdefault("save_responses", "failures")
        if args.stop_on:
            config["stop_on"] = args.stop_on
        if args.fail_fast:
            config["stop_on"] = "any-fail"
        if args.prompt_name and args.contract_check:
            config = select_custom_prompt(config, args.prompt_name)
        if args.contract_check:
            if not contract_fixtures_declared(config):
                raise ValueError(
                    "--contract-check requires validation_fixtures (top level or inside a custom prompt) or tools in the configuration"
                )
            report_data = check_contract(config)
            print(
                json.dumps(report_data, indent=2)
                if args.json
                else _format_contract_check(report_data)
            )
            if not report_data["ok"]:
                raise SystemExit(1)
            return
        if args.doctor:
            _require_text_model_ids(config.get("models", []))
            if not args.prompt_name and not args.interactive:
                validate_prompt_type(config)
            report_data = doctor_report(
                config, environment, today=retirement_data.today_utc()
            )
            print(
                json.dumps(report_data, indent=2)
                if args.json
                else _format_doctor(report_data)
                + redact_secrets(
                    _migrate_pointer(report_data.get("retirement", {}), args.config)
                ),
            )
            if not report_data["ok"]:
                raise SystemExit(1)
            _checked_retirement_exit(
                report_data["retirement"]["decision"],
                report_data["retirement"]["models"],
                args,
            )
            return
        if args.pricing_check:
            report_data = annotate_coverage(
                pricing_coverage_report(
                    model_catalog.resolve_models(config),
                    require_current_pricing=bool(config.get("require_current_pricing")),
                ),
                retirement_data.today_utc(),
            )
            print(json.dumps(report_data, indent=2))
            strict = args.require_fresh_data or bool(
                config.get("require_current_pricing")
            )
            if not pricing_check_passes(report_data, strict):
                raise SystemExit(1)
            if stale := report_data["summary"]["stale"]:
                print(
                    f"Warning: {_counted(stale, 'stale price')}; "
                    "add --require-fresh-data to exit 1.",
                    file=sys.stderr,
                )
            return
        owner_models = list(config.get("models", []))
        if args.changed_since:
            previous_models = _changed_since_models(
                parser, load_json(args.changed_since)
            )
            config["models"] = filter_changed_models(
                model_catalog.resolve_models(config), previous_models
            )
            config["discovery"] = []
        if args.catalog:
            print(
                json.dumps(
                    mask_base_urls(
                        catalog_output(model_catalog.resolve_models(config))
                    ),
                    indent=2,
                )
            )
            return
        profile_selector = (
            "quick-migration-check"
            if args.migration_check
            else args.tests or args.profiles
        )
        if args.prompt_name:
            config = select_custom_prompt(config, args.prompt_name)
        if args.interactive:
            selection = interactive_selection(
                config,
                input_fn=lambda prompt: _interactive_input(
                    prompt, json_output=args.json
                ),
                output_fn=lambda message: print(
                    message, file=sys.stderr if args.json else sys.stdout
                ),
                color=sys.stdout.isatty() and not args.json,
                clear_fn=_clear_screen
                if sys.stdout.isatty() and not args.json
                else None,
                prepare_only=args.dry_run,
                workflow=True,
                owner_models=owner_models,
            )
            if selection is None:
                return
            config, profile_selector = selection
            if config.pop("_interactive_action", None) == "preview":
                args.dry_run = True
            if not args.dry_run and any(
                model.get("provider") != "mock" for model in config["models"]
            ):
                if deferred_env_path is not None:
                    environment = _load_config_env_file(deferred_env_path, args, config)
                elif args.quick:
                    _load_quick_env_file(args)
        validate_prompt_type(config)
        # Other live routes send a number as it is, so they keep running.
        _require_text_model_ids(
            [m for m in config.get("models", []) if _live_run_reads_id_as_text(m)]
        )
        if args.dry_run:
            require_prompt_selection(config, profile_selector or config.get("profiles"))
            plan = dry_run_plan(
                config,
                profile_selector,
                today=retirement_data.today_utc(),
                owner_models=owner_models,
            )
            payload: dict[str, Any] = dry_run_output(plan)
            verification = None
            if args.approval_receipt and (
                args.interactive or not plan["budget_limits"]["violations"]
            ):
                receipt = create_approval_receipt(
                    plan,
                    note=args.approval_note,
                    expires_at=args.approval_expires_at,
                )
                write_approval_receipt(
                    args.approval_receipt,
                    receipt,
                    replace=args.replace_approval_receipt,
                )
                payload = {
                    "plan": dry_run_output(plan),
                    "approval_receipt": {
                        "path": str(args.approval_receipt),
                        "receipt": receipt,
                    },
                }
            if args.verify_approval_receipt:
                verification = verify_approval_receipt(
                    load_approval_receipt(args.verify_approval_receipt), plan
                )
                payload = {
                    "plan": dry_run_output(plan),
                    "approval_verification": verification,
                }
            print(
                json.dumps(redact_secrets(payload), indent=2)
                if args.json
                else redact_secrets(
                    # the interactive session already printed this plan
                    ("" if args.interactive else _format_dry_run_plan(plan))
                    + _migrate_pointer(plan["retirements"], args.config)
                ),
                end="" if not args.json else "\n",
            )
            if verification is not None and not args.json:
                print(
                    f"Approval receipt: {verification['state']} "
                    f"({verification['reason']})"
                )
            if verification is not None and not verification["ok"]:
                raise SystemExit(1)
            if not args.interactive:
                _raise_limit_breach(plan)
            _checked_retirement_exit(
                plan["retirements"]["decision"],
                _output_retirements(plan, retirement_data.today_utc()),
                args,
            )
            return
        check_budget(_budget_config(config, profile_selector))
        use_color = sys.stdout.isatty()
        with _result_dir_lock(args.output_dir, enabled=not args.no_save):
            result = runner.run_benchmark(
                config,
                profile_selector=profile_selector,
                selection={
                    "prompt": args.prompt_name,
                    "tests": canonical_test_selector(profile_selector)
                    if profile_selector and not args.migration_check
                    else None,
                    "environment": args.environment_name,
                    "migration_check": bool(args.migration_check),
                    "smoke": bool(args.smoke),
                },
                progress=(
                    (
                        lambda event: print(
                            redact_secrets(
                                format_progress_event(
                                    event, color=use_color and not args.json
                                )
                            ),
                            file=sys.stderr if args.json else sys.stdout,
                            flush=True,
                        )
                    )
                    if args.interactive
                    else None
                ),
            )
        result = runner.redact_result(result)
        if not args.no_save:
            path = runner.save_result(result, args.output_dir)
    except (KeyboardInterrupt, EOFError) as exc:
        if args.interactive:
            _prompt_unanswered(
                exc,
                "Benchmark cancelled; saved exports were kept.",
                f"{_IN_A_TERMINAL} (saved exports were kept)",
            )
        print(_NO_ARTIFACTS, file=sys.stderr)
        raise SystemExit(130) from None
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        parser.error(str(redact_secrets(str(exc))))
    baseline_diff: dict[str, Any] | None = None
    ci_failed = False
    if baseline_result is not None:
        baseline_diff = features.compare_results(baseline_result, result)
        ci_failed = args.ci and not baseline_diff["ok"]
        if args.json:
            result["baseline_diff"] = baseline_diff
    print(
        json.dumps(result, indent=2)
        if args.json
        else matrix_report(result)
        if args.matrix
        else runner.console_report(result, color=sys.stdout.isatty())
    )
    if baseline_diff is not None and not args.json:
        print(_format_diff(baseline_diff))
    if path is not None:
        print(f"Saved raw result to {path}", file=sys.stderr)
        if args.interactive:
            print(f"Saved report to {path.with_suffix('.md')}", file=sys.stderr)
            print(
                f"Saved decision summary to {path.with_suffix('.summary.md')}",
                file=sys.stderr,
            )
            print(
                f"Offline HTML: {_display_command()} report {shlex.quote(str(path))} "
                f"--output {shlex.quote(str(path.with_suffix('.html')))}",
                file=sys.stderr,
            )
    if ci_failed:
        raise SystemExit(1)
    if exit_code := _result_exit_code(result):
        raise SystemExit(exit_code)
    if args.approve_to and path is not None:
        try:
            interactive_promote_models(
                result, path, args.approve_to, input_fn=_interactive_input
            )
        except (KeyboardInterrupt, EOFError) as exc:
            saved = f"the result was saved to {path}"
            _prompt_unanswered(
                exc,
                f"Approval cancelled; {saved}.",
                f"{_IN_A_TERMINAL}, or use models approve PROVIDER:MODEL --from "
                f"RESULT ({saved})",
            )
        except ValueError as exc:
            print(
                f"{_display_command()}: error: {redact_secrets(str(exc))}; "
                f"the result was saved to {path}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None


if __name__ == "__main__":
    main()
