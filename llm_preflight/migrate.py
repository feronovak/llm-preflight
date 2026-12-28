"""Report which provider-named replacement applies to each retired config model.

The source config is never written and no replacement is inferred. No provider
is called unless `--run` finds a recorded approval receipt for the written plan.
The replacement is the bundled retirement row's `replacement` field and nothing
else. With an output path the replacement rows are also written to
a separate candidate config, which a human then previews and approves.
"""

from __future__ import annotations

import copy
import json
import os
import shlex
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from . import clock, constants, retirements
from . import plan as planning
from .approval import load_approval_receipt, verify_approval_receipt
from .call_sites import (
    model_key,
    old_data_line,
    overlay_line,
    text_lines,
    uncovered,
    unplaced_note,
    using,
    worst_first,
)
from .config import (
    apply_model_aliases,
    apply_smoke_mode,
    check_config,
    validate_config_shape,
)
from .model_data import active, active_label
from .providers import PROVIDER_DEFAULTS, bedrock_region
from .redaction import printable, redact_secrets
from .reporting import stale_exit_line, without_ci_exit_line
from .retirements import (
    chain_text,
    ci_decision,
    cleared_retirement,
    held_note,
    is_old_row,
    models_data_flag,
    oldest_row_age,
    output_fields,
    retirement_verdict,
    worst_decision,
)
from .scan.audit import scan_source

if TYPE_CHECKING:
    from .shapes import Plan

SCHEMA_VERSION = 1
_AFFECTED = {"retired", "retiring", "stale"}
_UNUSABLE = {"retired", "retiring"}
COPIED = ("provider", "base_url", "api_key_env", "api_version")
_DROPPED = ("aliases", "environments", "discovery", "base_url")
# The outcomes whose replacement is written for the user.
_REPLACED = {"candidate", "replacement_in_config"}
_CALL_LIMIT = 25
_SOURCE_HINT = "add --source DIR to list the SDK calls to change with the model ID"


def load_json_object(path: Path) -> dict[str, Any]:
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from None
    except RecursionError:
        raise ValueError(f"{path} is nested too deeply") from None
    if not isinstance(config, dict):
        raise ValueError(f"{path} must hold a JSON object")  # noqa: TRY004 - callers catch ValueError
    models = config.get("models")
    if not isinstance(models, list) or not models:
        raise ValueError("config must list at least one entry under 'models'")
    if not isinstance(config.get("aliases", {}), dict):
        raise ValueError("'aliases' must be an object")  # noqa: TRY004 - callers catch ValueError
    # Before the rows below, so a wrong type is reported by its setting.
    validate_config_shape(copy.deepcopy(config))
    config_as_read = config
    config = apply_model_aliases(config)
    for model in config["models"]:
        if not isinstance(model, dict) or not isinstance(model.get("model"), str):
            raise ValueError(  # noqa: TRY004 - callers catch ValueError
                "every 'models' entry must be an object with a 'model'"
            )
    check_config(config_as_read, runnable=False)
    return config


def model_provider(model: dict[str, Any]) -> str:
    provider: str = model.get("provider", "openai_compatible")
    return provider


def _public(model: dict[str, Any], key: str) -> str | None:
    return PROVIDER_DEFAULTS.get(model_provider(model), {}).get(key)


def model_route(model: dict[str, Any]) -> str:
    """The effective base URL, compared the way pricing does."""
    return str(model.get("base_url", _public(model, "base_url"))).rstrip("/")


def _custom_base_url(model: dict[str, Any]) -> bool:
    return "base_url" in model and model_route(model) != _public(model, "base_url")


def _custom_api_key_env(model: dict[str, Any]) -> bool:
    env = model.get("api_key_env")
    return bool(env) and env != _public(model, "api_key_env")


def _listed_key(model: dict[str, Any]) -> tuple[str, str, str]:
    return (
        model_provider(model),
        retirements.catalog_id(model["model"]),
        model_route(model),
    )


def _outcome(
    verdict: dict[str, Any],
    model: dict[str, Any],
    listed: set[tuple[str, str, str]],
    today: date,
) -> str:
    replacement = verdict.get("replacement")
    if verdict["status"] == "alias_unmapped":
        return "alias_unmapped"
    if verdict["status"] not in _AFFECTED:
        return "not_affected"
    if is_old_row(verdict["as_of"], today):
        return "snapshot_stale"
    if not replacement:
        return "no_named_replacement"
    if verdict["replacement_status"] in _UNUSABLE:
        return "replacement_unusable"
    if (model_provider(model), replacement, model_route(model)) in listed:
        return "replacement_in_config"
    if _custom_base_url(model):
        return "route_base_url"
    if model.get("headers"):
        return "route_headers"
    return "candidate"


_NEXT = {
    "candidate": "{replacement} is the provider-named replacement; preview it with: {command}",
    "replacement_in_config": "{replacement} is already in this config; run --dry-run on this config",
    "route_base_url": (
        "the provider names {replacement} for its public route, but this row sets "
        "a custom base_url; check that your route serves {replacement}, add it to "
        "this config by hand with your own prices, then run --dry-run on this config"
    ),
    "route_headers": (
        "this row sets custom headers that are not copied; add {replacement} by hand, "
        "then run --dry-run on this config"
    ),
    "replacement_unusable": (
        "{replacement} is itself {replacement_status}; read {source_url} and choose "
        "a replacement by hand"
    ),
}
_NEXT_CANDIDATE_KEY_ENV = (
    "{replacement} is the provider-named replacement; keep this row's api_key_env "
    "when you add it; preview it with: {command}"
)


_SELECTION_HINT = " with --prompt NAME or --tests NAME,..."
# The outcomes whose next step ends in "run --dry-run on this config".
_RUNS_DRY_RUN = {"replacement_in_config", "route_base_url", "route_headers"}


def _next_step(
    outcome: str, verdict: dict[str, Any], model: dict[str, Any], unselected: bool
) -> str:
    if outcome == "snapshot_stale":
        overlay = active() if verdict.get("data_source") == "overlay" else None
        name = overlay.label if overlay else "llm-preflight"
        return f"update {name} or review {verdict['source_url']}"
    template = _NEXT.get(outcome)
    if template is None:
        step: str = verdict["next_step"]
        return step
    if outcome == "candidate" and _custom_api_key_env(model):
        template = _NEXT_CANDIDATE_KEY_ENV
    if unselected and outcome in _RUNS_DRY_RUN:
        template += _SELECTION_HINT
    return template.format_map({**verdict, "command": verdict.get("next_command")})


def _entry(
    model: dict[str, Any],
    verdict: dict[str, Any],
    listed: set[tuple[str, str, str]],
    today: date,
    unselected: bool,
) -> dict[str, Any]:
    outcome = _outcome(verdict, model, listed, today)
    stale = outcome == "snapshot_stale"
    return {
        "provider": printable(model_provider(model)),
        "model": printable(model["model"]),
        "status": verdict["status"],
        "retirement_date": verdict.get("retirement_date"),
        "source_url": verdict.get("source_url"),
        "outcome": outcome,
        "replacement": verdict.get("replacement"),
        "replacement_status": None if stale else verdict.get("replacement_status"),
        "replaced_by_existing_row": outcome == "replacement_in_config",
        "smoke": None,
        "next_step": _next_step(outcome, verdict, model, unselected),
        **output_fields(
            model_provider(model),
            model["model"],
            verdict,
            today,
            bedrock_region(model.get("base_url")),
        ),
    }


def _field_label(row: dict[str, Any], field: str) -> str:
    value = row.get(field)
    return printable(str(value)) if value else "the provider default"


def _row_for(
    model: dict[str, Any], entry: dict[str, Any], models: list[dict[str, Any]]
) -> tuple[tuple[str, str], dict[str, Any]] | None:
    """The candidate row for one entry: a new row, or the user's own, verbatim."""
    replacement = entry["replacement"]
    key = (model_provider(model), replacement)
    if entry["outcome"] == "candidate":
        return key, {"model": replacement} | {k: model[k] for k in COPIED if k in model}
    if entry["outcome"] == "replacement_in_config":
        want = (*key, model_route(model))
        return key, copy.deepcopy(next(m for m in models if _listed_key(m) == want))
    return None


def _hand_added(row: dict[str, Any]) -> str | None:
    """Why an own row is not copied: only a public route can be copied safely."""
    if row.get("headers"):
        return "sets headers"
    if _custom_base_url(row):
        return "sets a custom base_url"
    return None


def unique_rows(
    models: list[dict[str, Any]], entries: list[dict[str, Any]]
) -> tuple[dict[tuple[str, str], dict[str, Any]], list[str]]:
    """One public-route row per provider and replacement; the first row wins."""
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    warnings: list[str] = []
    for model, entry in zip(models, entries, strict=True):
        found = _row_for(model, entry, models)
        if found is None:
            continue
        key, row = found
        name = printable(row["model"])
        reason = _hand_added(row)
        if reason:
            warnings.append(
                f"{name} {reason}, which is not copied; add it to a candidate "
                "config by hand"
            )
            continue
        kept = rows.setdefault(key, row)
        warnings.extend(
            f"{name} is named for several rows with different {field}; kept "
            f"{_field_label(kept, field)}, dropped {_field_label(row, field)}"
            for field in ("api_key_env", "api_version")
            if kept.get(field) != row.get(field)
        )
    return rows, list(dict.fromkeys(warnings))


def _redacted_structure(before: Any, after: Any, path: str = "") -> list[str]:
    """JSON paths whose non-string value redaction replaced, keys only."""
    if isinstance(before, dict) and isinstance(after, dict):
        found: list[str] = []
        # Two keys can be masked to one text, which leaves `after` shorter.
        for (_, value), (key, masked) in zip(
            before.items(), after.items(), strict=False
        ):
            found += _redacted_structure(value, masked, f"{path}.{key}".lstrip("."))
        return found
    if isinstance(before, list) and isinstance(after, list):
        found = []
        for index, (value, masked) in enumerate(zip(before, after, strict=True)):
            found += _redacted_structure(value, masked, f"{path}[{index}]")
        return found
    return [] if isinstance(before, str) or before == after else [path]


def _structure_message(paths: list[str]) -> str:
    return (
        "redaction would replace non-string values in the candidate config "
        f"({printable(', '.join(paths))}); no candidate is written"
    )


def _candidate_config(
    config: dict[str, Any], rows: list[dict[str, Any]]
) -> dict[str, Any]:
    if not isinstance(config.get("name", ""), str):
        raise ValueError("'name' must be a string")  # noqa: TRY004 - callers catch ValueError
    candidate = {k: copy.deepcopy(v) for k, v in config.items() if k not in _DROPPED}
    candidate["models"] = rows
    candidate = apply_smoke_mode(candidate)
    candidate.setdefault("save_responses", "failures")
    return candidate


def check_output(
    config_path: Path, output: Path, replace: bool, reading: bool = False
) -> None:
    """Refuse an output path that could clobber or escape the config directory."""
    if output.parent.resolve() != config_path.parent.resolve():
        raise ValueError("--output must be in the config's directory")
    if output.exists() and output.samefile(config_path):
        raise ValueError("--output cannot be the source config")
    if output.is_symlink():
        raise ValueError("--output cannot be a symbolic link")
    if output.exists() and not replace and not reading:
        raise ValueError(f"{output} exists; add --replace to overwrite it")


def _publish(temp: Path, output: Path, replace: bool) -> None:
    if replace:
        os.replace(temp, output)
        return
    os.link(temp, output)
    temp.unlink()


def _write_checked(
    output: Path,
    candidate: dict[str, Any],
    replace: bool,
    plan_for: Callable[[Path], Plan] | None,
) -> Plan | None:
    """Write beside `output`, plan from that file, and only then publish it."""
    handle, name = tempfile.mkstemp(
        dir=output.parent, prefix=".migrate-", suffix=".json"
    )
    temp = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(candidate, indent=2) + "\n")
        plan = plan_for(temp) if plan_for else None
        _publish(temp, output, replace)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return plan


def _quoted(path: Path) -> str:
    return shlex.quote(printable(str(path)))


def _commands(config_path: Path, output: Path) -> tuple[str, str]:
    receipt = _quoted(output.parent / f"{output.stem}.approval.json")
    record = (
        f"llm-preflight {_quoted(output)} --dry-run --approval-receipt {receipt} "
        '--approval-note "<why you approve this spend>" '
        "--approval-expires-at <ISO-8601 time with timezone>"
        f"{models_data_flag()}"
    )
    run = (
        f"llm-preflight migrate {_quoted(config_path)} --output {_quoted(output)} "
        f"--run --verify-approval-receipt {receipt}{models_data_flag()}"
    )
    return record, run


_UNBOUNDED_STEP = (
    "the plan is unbounded: a replacement has no bundled price; add that model to "
    "the source config with your own input_cost_per_million and "
    "output_cost_per_million, then run migrate again"
)


def _unbounded_step(config: dict[str, Any], today: date) -> str:
    """What to change so that the plan has a maximum cost."""
    reason = planning.unknown_cost_reason(config, today=today)
    if reason is None:
        return _UNBOUNDED_STEP
    return (
        f"the plan is unbounded: {reason}; change that in the source config, "
        "then run migrate again"
    )


_PROMPTS_ONLY_STEP = (
    "select a custom prompt before running the benchmark: this config has only "
    "'prompts', so no plan or cost is shown; in the source config, set 'profiles' "
    "to the prompt names to run, or add a 'prompt', then run migrate again"
)


def prompts_only(config: dict[str, Any]) -> bool:
    """Whether nothing says which of `prompts` to send, so no plan can be priced."""
    return (
        bool(config.get("prompts"))
        and config.get("prompt") is None
        and not config.get("profiles")
    )


def _no_plan_approval() -> dict[str, Any]:
    return {
        "state": "missing",
        "reason": "this config has only 'prompts', so there is no plan to approve",
    }


_ADOPT = (
    "smoke done for {replacement}; adopting it in your config and code is your "
    "step, migrate never edits them and the source config is unchanged"
)


def _after_smoke(replacement: str, smoke: dict[str, Any]) -> str:
    """Adoption only after a pass; otherwise the reason and the saved result."""
    if smoke["state"] == "pass":
        return _ADOPT.format(replacement=replacement)
    return (
        f"smoke {smoke['state']} for {replacement}: {smoke['reason']}; read the "
        f"saved result at {printable(str(smoke['result_path']))} and do not adopt "
        f"{replacement} until a smoke passes"
    )


def _rewrite_command(config_path: Path, output: Path) -> str:
    return (
        f"llm-preflight migrate {_quoted(config_path)} --output {_quoted(output)} "
        f"--replace{models_data_flag()}"
    )


def _approval(receipt_path: Path, plan: Plan) -> dict[str, Any]:
    """Receipt state against the plan; an unreadable receipt is reported."""
    try:
        receipt = load_approval_receipt(receipt_path)
    except FileNotFoundError:
        return {"state": "missing", "reason": "no receipt file at that path"}
    except (OSError, ValueError, RecursionError):
        return {"state": "invalid", "reason": "receipt file is unreadable"}
    try:
        verdict = verify_approval_receipt(receipt, plan)
    except (ValueError, OverflowError):
        return {"state": "invalid", "reason": "receipt expiry is invalid"}
    state, reason = verdict["state"], verdict["reason"]
    if state == "recorded":
        bounds = {
            "possible_requests": plan.get("possible_requests"),
            "maximum_estimated_cost_usd": plan.get("maximum_estimated_cost_usd"),
        }
        if receipt.get("bounds") != bounds:
            state, reason = "mismatch", "receipt bounds differ from the plan's"
        elif bounds["maximum_estimated_cost_usd"] is None:
            state, reason = "unbounded", "the plan has no maximum cost"
    return {"state": state, "reason": reason}


def _disk_difference(output: Path, candidate: dict[str, Any]) -> str | None:
    """Why the file on disk is not the derived candidate; None when it is."""
    if not output.exists():
        return "the candidate file does not exist"
    try:
        same = json.loads(output.read_text(encoding="utf-8")) == candidate
    except (OSError, ValueError, RecursionError):
        same = False
    return None if same else "the file on disk is not what migrate derives now"


def smoked_rows(
    models: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    rows: dict[tuple[str, str], dict[str, Any]],
) -> list[int]:
    """Source rows a smoke covers: written row, same effective route."""
    covered = []
    for index, (model, entry) in enumerate(zip(models, entries, strict=True)):
        if entry["outcome"] not in {"candidate", "replacement_in_config"}:
            continue
        row = rows.get((model_provider(model), entry["replacement"]))
        if row is not None and model_route(row) == model_route(model):
            covered.append(index)
    return covered


def _attempts_sent(sample: dict[str, Any]) -> int:
    """Provider attempts one sample made; a missing key stops before any call.

    A rejected key (HTTP 401 or 403) shares the `credentials` category but was sent.
    """
    if sample.get("failure_category") == "credentials" and str(
        sample.get("error")
    ).startswith("environment variable "):
        return 0
    return int(sample.get("attempts", 1))


def _smoke_summary(outcome: dict[str, Any]) -> dict[str, Any]:
    result = outcome["result"]
    decision = result["decision"]
    return {
        "state": decision["state"],
        "reason": decision.get("reason"),
        "result_path": outcome["path"],
        "requests": sum(
            _attempts_sent(sample)
            for model in result["models"]
            for sample in model.get("samples", [])
        ),
    }


def _calls_to_change(
    source: Path,
    config: Path,
    models: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    today: date,
) -> tuple[list[dict[str, Any]] | None, list[str], dict[str, Any]]:
    """The calls under `source` that use a replaced model, what was missed, and
    what was scanned. No list at all when no file could be read."""
    replaced = {
        model_key(model_provider(model), model["model"], today)
        for model, entry in zip(models, entries, strict=True)
        if entry["outcome"] in _REPLACED
    }
    audit, calls = scan_source(source, today)
    scan = {"path": audit["root"], "files_scanned": audit["files_scanned"]}
    if not audit["files_scanned"]:
        unread = f"calls were not checked: no source file was read under {scan['path']}"
        return None, [unread], scan
    sites = using(audit["call_sites"], calls, replaced, today)
    if not replaced:
        return sites, [], scan
    names = {name for _, name in replaced}
    root = Path(audit["root"])
    places = [
        (item["path"], item["line"], name)
        for item in audit["references"]
        if item["model"]
        # The config being migrated names its models without calling them.
        and (root / item["path"]).resolve() != config.resolve()
        and (name := model_key(cast("str", item["provider"]), item["model"], today)[1])
        in names
    ]
    note = unplaced_note(
        audit,
        calls,
        {provider for provider, _ in replaced},
        uncovered(places, audit, calls, sites, today),
    )
    return sites, [note] if note else [], scan


@dataclass(frozen=True)
class _Request:
    """What `build_report` was asked to do with the candidate config."""

    path: Path
    today: date
    output: Path | None
    replace: bool
    plan_for: Callable[[Path], Plan] | None
    run: bool
    receipt: Path | None
    smoke_for: Callable[[Path], dict[str, Any]] | None

    @property
    def reading(self) -> bool:
        """The candidate file must already exist and is never written."""
        return self.run or self.receipt is not None


@dataclass
class _Findings:
    """The report parts that the candidate config adds to."""

    entries: list[dict[str, Any]]
    decisions: list[str]
    warnings: list[str]
    next_steps: list[str]
    candidate_config: dict[str, Any] | None = None
    plan: Plan | None = None
    approval: dict[str, Any] = field(default_factory=lambda: {"state": "missing"})
    smoke: dict[str, Any] | None = None


def _verdicts(models: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    return [
        retirement_verdict(
            model_provider(m),
            m["model"],
            today,
            region=bedrock_region(m.get("base_url")),
        )
        for m in models
    ]


def _safe_candidate(
    config: dict[str, Any],
    rows: list[dict[str, Any]],
    writing: bool,
    warnings: list[str],
) -> dict[str, Any] | None:
    """The redacted candidate, or None when redaction would break it.

    Raises instead of returning None when the candidate was to be written.
    """
    candidate = _candidate_config(config, rows)
    safe: dict[str, Any] = redact_secrets(candidate)
    broken = _redacted_structure(candidate, safe)
    if broken and writing:
        raise ValueError(_structure_message(broken))
    if broken:
        warnings.append(_structure_message(broken))
        return None
    if safe != candidate:
        warnings.append("secret-shaped values were redacted in the candidate config")
    return safe


def _write_replacements(
    request: _Request,
    output: Path,
    safe: dict[str, Any],
    rows: dict[tuple[str, str], dict[str, Any]],
    entries: list[dict[str, Any]],
) -> Plan | None:
    """Write the candidate; a refusal of its plan names the replacements."""
    try:
        return _write_checked(output, safe, request.replace, request.plan_for)
    except ValueError as refusal:
        swaps = ", ".join(
            f"{entry['model']} with {printable(entry['replacement'])}"
            for entry in entries
            if (entry["provider"], entry["replacement"]) in rows
        )
        raise ValueError(f"replacing {swaps}: {refusal}") from None


def _approval_steps(
    request: _Request,
    output: Path,
    safe: dict[str, Any],
    difference: str | None,
    found: _Findings,
) -> None:
    """The receipt state and what to do next for the candidate at `output`."""
    unselected = prompts_only(safe)
    record, run_command = _commands(request.path, output)
    if unselected:
        # `plan_for` still ran, to refuse a bad config; its price is
        # that of an empty prompt.
        found.plan = None
        if not difference:
            found.approval = _no_plan_approval()
        found.warnings.append(_PROMPTS_ONLY_STEP)
        found.next_steps.append(_PROMPTS_ONLY_STEP)
    if found.plan and request.receipt is not None:
        found.approval = _approval(request.receipt, found.plan)
    if found.plan and found.plan["maximum_estimated_cost_usd"] is None:
        found.next_steps.append(_unbounded_step(safe, request.today))
    if difference:
        then = "" if unselected else ", then record a new approval"
        found.next_steps.append(
            f"{difference}; rewrite it{then}: {_rewrite_command(request.path, output)}"
        )
    elif not unselected:
        found.approval |= {"record_command": record, "run_command": run_command}
        found.next_steps += [
            f"record approval: {record}",
            f"then run the smoke: {run_command}",
        ]


def _add_smoke(smoke: dict[str, Any], covered: list[int], found: _Findings) -> None:
    """Put the smoke's answer on the rows it covered."""
    found.smoke = smoke
    for index in covered:
        entry = found.entries[index]
        found.decisions[index] = smoke["state"]
        entry["smoke"] = {"state": smoke["state"]}
        entry["next_step"] = _after_smoke(entry["replacement"], smoke)
    found.next_steps = list(
        dict.fromkeys(entry["next_step"] for entry in found.entries)
    )


def _add_candidate(
    request: _Request,
    config: dict[str, Any],
    rows: dict[tuple[str, str], dict[str, Any]],
    found: _Findings,
) -> None:
    """Write or compare the candidate config, then plan, approve and smoke it."""
    output = request.output
    safe = _safe_candidate(
        config, list(rows.values()), output is not None, found.warnings
    )
    if safe is None:
        return
    found.candidate_config = {"path": None, "config": safe}
    if output is None:
        found.next_steps.append(
            "add --output PATH to write the candidate config and see its plan"
        )
        return
    difference = _disk_difference(output, safe) if request.reading else None
    if difference:
        found.approval = {"state": "candidate_changed", "reason": difference}
    elif not request.reading:
        found.plan = _write_replacements(request, output, safe, rows, found.entries)
    elif request.plan_for:
        found.plan = request.plan_for(output)
    found.candidate_config["path"] = str(output)
    _approval_steps(request, output, safe, difference, found)
    if request.run and found.approval["state"] == "recorded" and request.smoke_for:
        smoke = _smoke_summary(request.smoke_for(output))
        _add_smoke(smoke, smoked_rows(config["models"], found.entries, rows), found)


def build_report(
    path: Path,
    today: date,
    *,
    output: Path | None = None,
    replace: bool = False,
    plan_for: Callable[[Path], Plan] | None = None,
    run: bool = False,
    receipt: Path | None = None,
    smoke_for: Callable[[Path], dict[str, Any]] | None = None,
    source: Path | None = None,
    source_hint: bool = False,
) -> dict[str, Any]:
    """The outcome table for one config; raises ValueError on a bad config.

    With `output`, the replacement rows are written there and `plan_for` builds
    the dry-run plan from that file, the way `--dry-run` would load it. With
    `run` or `receipt` the file must already exist: it is compared, never
    written, and `smoke_for` runs only when the receipt gate passes.

    `source` is scanned for the calls to change. It never is on the paid path,
    and nothing it holds changes the decision.
    """
    request = _Request(path, today, output, replace, plan_for, run, receipt, smoke_for)
    config = load_json_object(path)
    if output is not None:
        check_output(path, output, replace, request.reading)
    models = config["models"]
    listed = {_listed_key(m) for m in models}
    verdicts = _verdicts(models, today)
    entries = [
        _entry(m, v, listed, today, prompts_only(config))
        for m, v in zip(models, verdicts, strict=True)
    ]
    warnings = []
    if "discovery" in config:
        warnings.append("discovery is ignored; only explicit models are read")
    rows, row_warnings = unique_rows(models, entries)
    warnings.extend(row_warnings)
    call_sites = scan = None
    if source is not None and not request.reading:
        call_sites, notes, scan = _calls_to_change(source, path, models, entries, today)
        warnings.extend(notes)
    next_steps = list(dict.fromkeys(entry["next_step"] for entry in entries))
    decisions = [v["decision"] for v in verdicts]
    found = _Findings(entries, decisions, warnings, next_steps)
    if rows:
        _add_candidate(request, config, rows, found)
    if source_hint and source is None and not request.reading:
        found.next_steps.append(_SOURCE_HINT)
    report = {
        "schema_version": SCHEMA_VERSION,
        "kind": "migrate",
        "decision": worst_decision(decisions),
        "models": entries,
        "call_sites": call_sites,
        "call_sites_scan": scan,
        "candidate_config": found.candidate_config,
        "plan": found.plan,
        "approval": found.approval,
        "smoke": found.smoke,
        "paid_requests_made": found.smoke["requests"] if found.smoke else 0,
        "warnings": found.warnings,
        "next_steps": found.next_steps,
        "models_data": active_label(),
    }
    redacted: dict[str, Any] = redact_secrets(report)
    return redacted


def unsmoked(report: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows a smoke did not answer."""
    return [entry for entry in report["models"] if not entry.get("smoke")]


def exit_decision(
    report: dict[str, Any],
    run: bool,
    require_fresh: bool,
    ci: bool = False,
    today: date | None = None,
) -> str:
    """The decision the exit code follows.

    `--run` keeps the reported decision and `--ci` alone only warns on stale
    rows. Under `--ci` a shutdown a default data file does not report counts.
    """
    if run and not ci:
        return str(report["decision"])
    return ci_decision(
        report["decision"], unsmoked(report), run or require_fresh, today
    )


def exit_code(decision: str, ci: bool, run: bool = False) -> int:
    return constants.EXIT_CODES.get(decision, 0) if ci or run else 0


def _exit_line(
    report: dict[str, Any], ci: bool, run: bool, require_fresh: bool, today: date
) -> str:
    decision = exit_decision(report, run, require_fresh, ci, today)
    code = constants.EXIT_CODES.get(decision, 0)
    if decision == "pass" != report["decision"]:
        return stale_exit_line(ci)
    if run:
        return f"Exit {code} (--run)."
    if ci:
        return f"Exit {code} (--ci)."
    return without_ci_exit_line(code)


def _written_line(report: dict[str, Any], reading: bool) -> str:
    if report["smoke"]:
        return (
            "Source config unchanged; only the smoke result files were written and "
            f"{report['paid_requests_made']} provider requests were made."
        )
    if reading:
        return (
            "Source config unchanged; nothing was written and no provider was called."
        )
    candidate = report["candidate_config"]
    if candidate and candidate["path"]:
        return (
            "Source config unchanged; only the candidate config was written "
            "and no provider was called."
        )
    return "Source config unchanged; nothing was written and no provider was called."


def _unbounded_label(config: dict[str, Any], today: date) -> str:
    """A missing price, unless a setting is the cause; the next step names it."""
    if planning.unknown_cost_reason(config, today=today):
        return "unbounded"
    return "unbounded (a model has no price)"


def _plan_line(plan: Plan, config: dict[str, Any], today: date) -> str:
    maximum = plan["maximum_estimated_cost_usd"]
    estimated = plan["estimated_cost_usd"]
    return (
        f"Plan: {plan['requests']} requests, estimated "
        f"{'unknown' if estimated is None else f'${estimated}'}, maximum "
        f"{_unbounded_label(config, today) if maximum is None else f'${maximum}'}"
    )


def _candidate_lines(report: dict[str, Any], today: date) -> list[str]:
    candidate = report["candidate_config"]
    if not candidate:
        return []
    if not candidate["path"]:
        return ["Candidate config: not written (add --output PATH)"]
    approval = report["approval"]
    lines = [f"Candidate config: {printable(candidate['path'])}"]
    if report["plan"]:
        lines.append(_plan_line(report["plan"], candidate["config"], today))
        if report["plan"]["maximum_estimated_cost_usd"] is None:
            lines.append(f"Next: {_unbounded_step(candidate['config'], today)}")
    reason = approval.get("reason", "no receipt is recorded for this plan")
    lines.append(f"Approval: {approval['state']} — {reason}")
    if report["smoke"]:
        smoke = report["smoke"]
        lines.append(
            f"Smoke: {smoke['state']} ({smoke['requests']} requests); "
            f"result {printable(str(smoke['result_path']))}"
        )
        return lines
    if approval["state"] == "candidate_changed":
        lines.extend(
            f"Next: {step}"
            for step in report["next_steps"]
            if step.startswith(approval["reason"])
        )
    if "record_command" in approval:
        lines += [
            f"  Record approval: {approval['record_command']}",
            f"  Then run the smoke: {approval['run_command']}",
        ]
    return lines


def _call_site_lines(report: dict[str, Any], paid: bool, today: date) -> list[str]:
    sites, scan = report.get("call_sites"), report.get("call_sites_scan")
    if scan is None:
        # The paid path never scans, so there is nothing to point at.
        return [] if paid else [f"Calls to change: not checked; {_SOURCE_HINT}."]
    where = printable(scan["path"])
    if sites is None:
        return [f"Calls to change: not checked; no source file was read under {where}."]
    read = scan["files_scanned"]
    checked = (
        f"Checked: Anthropic Messages calls in Python under {where} "
        f"({read} {'file' if read == 1 else 'files'} read)."
    )
    if not sites:
        return [f"Calls to change: none found that use a replaced model. {checked}"]
    results = [site["result"] for site in sites]
    breaking, review = results.count("still_breaks"), results.count("needs_review")
    one = len(sites) == 1
    lines = [
        (
            f"Calls to change: {len(sites)} {'uses' if one else 'use'} a replaced "
            f"model; {breaking} still {'breaks' if breaking == 1 else 'break'}, "
            f"{review} {'needs' if review == 1 else 'need'} review. {checked}"
        )
    ]
    if note := overlay_line(sites, {}, today):
        lines.append(note)
    if note := old_data_line(sites):
        lines.append(note)
    worst = sorted(sites, key=worst_first)
    for site in worst[:_CALL_LIMIT]:
        lines.extend(text_lines(site))
    if (hidden := len(sites) - _CALL_LIMIT) > 0:
        lines.append(f"  {hidden} more — use --json")
    return lines


# The command's flags, and the one date it uses for every line. RUF100: the
# file's ignore hides PLR0913 in a plain run, and the baseline count still reads this.
def format_report(  # noqa: PLR0913, RUF100
    report: dict[str, Any],
    ci: bool = False,
    run: bool = False,
    reading: bool = False,
    require_fresh: bool = False,
    *,
    today: date | None = None,
) -> str:
    """Text rendered from the report dict only."""
    today = today or clock.today_utc()
    line = _exit_line(report, ci, run, require_fresh, today)
    if (ci or not run) and (held := held_note(unsmoked(report), today)):
        line = f"{line.removesuffix('.')}; {held}."
    lines = [
        f"Decision: {report['decision']}. {oldest_row_age(today)}",
        line,
        _written_line(report, reading or run),
    ]
    lines.extend(f"Warning: {warning}" for warning in report["warnings"])
    for entry in report["models"]:
        replacement = entry["replacement"]
        arrow = f" -> {replacement}" if replacement else ""
        if chain := chain_text(entry.get("replacement_chain")):
            arrow = f" -> {chain}"
        elif entry["replacement_status"]:
            arrow += f" ({entry['replacement_status']})"
        lines.append(
            f"  {entry['provider']}:{entry['model']} — {entry['status']} "
            f"[{entry['outcome']}]{arrow}"
        )
        if entry["retirement_date"]:
            lines.append(f"    Date: {entry['retirement_date']}")
        if entry["source_url"]:
            lines.append(f"    Source: {entry['source_url']}")
        lines.append(f"    Next: {entry['next_step']}")
        name = f"{entry['provider']}:{entry['model']}"
        if message := cleared_retirement(name, entry):
            lines.append(f"    Overlay: {message}")
    lines.extend(_call_site_lines(report, run or reading, today))
    lines.extend(_candidate_lines(report, today))
    return "\n".join(lines) + "\n"
