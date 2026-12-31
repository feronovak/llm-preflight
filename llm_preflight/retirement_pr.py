"""Turn retiring literal model IDs in a repository into one checked fix.

`prepare` edits the literal IDs that `--audit-source` reports to the replacement
the bundled retirement row names, and builds the pull request body with a
three-state verdict. It calls no provider. The one paid check, `migrate`'s
bounded smoke, runs only on a valid approval comment whose bounds cover the plan
rebuilt now. The comment is the authorizing act; nothing here merges anything.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess  # nosec B404 - only CalledProcessError is used; run_git starts Git
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from . import clock, redaction
from . import compare as comparison
from . import plan as planning
from .approval import create_approval_receipt, plan_sha256, write_approval_receipt
from .call_sites import model_key, uncovered, unplaced_note, using
from .git import run_git
from .migrate import (
    COPIED,
    build_report,
    check_output,
    exit_code,
    model_provider,
    model_route,
    prompts_only,
    smoked_rows,
    unique_rows,
)
from .migrate import load_json_object as _load_config
from .model_data import catalog_id
from .private_files import file_sha256
from .redaction import redact_except_locales, redact_secrets
from .retirement_edits import EditBatch
from .retirements import FINDING_STATUSES, is_old_row
from .scan.audit import VERTEX_DATE, audit_source, scan_source
from .scan.files import display_path
from .scan.formats import joined_spans, naming_spans, scan_positions
from .scan.python import SourceFile

if TYPE_CHECKING:
    from .shapes import AuditReference, AuditReport, Plan

SCHEMA_VERSION = 1
BRANCH = "llm-preflight/retirement-fix"
TITLE = "Replace retiring model IDs"
CANDIDATE_NAME = "retirement-candidate.json"
RECEIPT_MINUTES = 15
MAX_COMMENT_BYTES = 4096

_APPROVAL = re.compile(
    r"/llm-preflight approve requests=(\d+) max-usd=(\d+(?:\.\d+)?) plan=([0-9a-f]{8})"
)
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_-]{0,38})")
_AFFECTED = {"retired", "retiring"}
_OVERRIDES = "contract_row_has_overrides"
_NOT_COVERED = "contract_row_not_covered"
_CONFIG_OVERRIDES = "config_row_has_overrides"
_NOT_USED = "not_used_as_model"
_BLOCKING = {_OVERRIDES, _NOT_COVERED}
_WORKFLOWS = (".github", "workflows")
_CALL_ROWS = 25
_SHOWN_PATHS = 3
_LFS_POINTER = re.compile(
    r"version https://git-lfs\.github\.com/spec/v1\n"
    r"oid sha256:([0-9a-f]{64})\nsize ([0-9]+)\n"
)


def _redact_places(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        redact_secrets(item) | {"path": redact_except_locales(item["path"])}
        for item in items
    ]


def _replacement_id(model: str, replacement: str) -> str:
    """The replacement under the same provider prefix the source used."""
    return model[: len(model) - len(catalog_id(model))] + replacement


def _in_workflows(target: Path) -> bool:
    """Whether the file written is under a `.github/workflows` directory.

    The check is on the resolved target, so a symlink to a workflow and a
    `--source` set below `.github` are both caught.
    """
    parts = target.parts
    return any(parts[i : i + 2] == _WORKFLOWS for i in range(len(parts) - 1))


def _is_record(target: Path) -> bool:
    """llm-preflight's own evidence: a record of what was approved or run."""
    if ".llm-preflight" in target.parts or target.name.endswith(".preflight.json"):
        return True
    if target.suffix != ".json":
        return False
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(data, dict) and "approvals" in data


def _submodule_dirs(root: Path) -> list[Path]:
    """Resolved directories of the gitlinks Git tracks below root."""
    try:
        listing = run_git(root, "ls-files", "-z", "--stage").stdout
    except (OSError, ValueError, subprocess.CalledProcessError):
        return []
    directories = []
    for entry in listing.split("\0"):
        mode, _, rest = entry.partition(" ")
        if mode == "160000":
            directories.append((root / rest.partition("\t")[2]).resolve())
    return directories


def _skip_reason(
    reference: AuditReference,
    today: date,
    protected: set[Path],
    root: Path,
    submodules: list[Path],
) -> str | None:
    verdict = reference["retirement"]
    status: str = verdict["status"]
    if status not in _AFFECTED and status != "stale":
        return status
    if status == "stale" or is_old_row(verdict["as_of"], today):
        return "snapshot_stale"
    if not verdict.get("replacement"):
        return "no_named_replacement"
    if verdict.get("replacement_status") in _AFFECTED:
        return "replacement_unusable"
    target = (root / reference["path"]).resolve()
    if any(target.is_relative_to(directory) for directory in submodules):
        return "submodule"
    if _in_workflows(target):
        return "workflow_file"
    if target in protected:
        return "candidate_file"
    if _is_record(target):
        return "llm_preflight_record"
    if target != root.resolve() / reference["path"]:
        return "symlinked_file"
    return None


def _skip(item: Mapping[str, Any], reason: str) -> dict[str, Any]:
    """The record of a place that is left unchanged."""
    return {key: item[key] for key in ("path", "line", "model")} | {"reason": reason}


def collect_swaps(
    root: Path,
    today: date,
    protected: set[Path],
    references: list[AuditReference] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Swappable references and the reported ones that are skipped, with why."""
    swaps: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    submodules = _submodule_dirs(root)
    if references is None:
        references = audit_source(root, today)["references"]
    for reference in references:
        verdict = reference["retirement"]
        if verdict["status"] not in FINDING_STATUSES:
            continue
        reason = _skip_reason(reference, today, protected, root, submodules)
        if reason:
            skipped.append(_skip(reference, reason))
            continue
        unverified = verdict.get("replacement_status") == "unknown"
        swaps.append(
            {
                "path": reference["path"],
                "line": reference["line"],
                "model": reference["model"],
                **({"replacement_status": "unknown"} if unverified else {}),
                "provider": reference["provider"],
                "replacement": _replacement_id(
                    cast("str", reference["model"]), verdict["replacement"]
                ),
                "retirement_date": verdict.get("retirement_date"),
                "source_url": verdict.get("source_url"),
            }
        )
    return swaps, skipped


def _id_spans(
    text: str, suffix: str
) -> tuple[
    dict[tuple[int, str], list[tuple[int, int]]],
    set[tuple[int, str]],
    dict[tuple[int, str], set[str]],
]:
    """By line and ID, the spans to replace, where the ID is only a name, and
    why each form written with an `@` suffix is not edited.

    Only text that is exactly the old ID is replaced: a longer ID, one with a
    suffix, or one written as several strings, is left alone. So is a key,
    comparison or lookup.
    """
    positions = []
    suffixed: dict[tuple[int, str], set[str]] = {}
    source = SourceFile(text)
    for position in scan_positions(source, suffix):
        if position.kind != "reference":
            continue
        if text[position.end : position.end + 1] == "@":
            dated = VERTEX_DATE.match(text, position.end)
            suffixed.setdefault((position.line, position.value), set()).add(
                "alias_unmapped" if dated else "token_not_found"
            )
        elif text[position.start : position.end] == position.value:
            positions.append(position)
    spans = [(p.start, p.end) for p in positions]
    names = naming_spans(source, suffix, spans)
    joined = joined_spans(source, suffix, spans)
    used: dict[tuple[int, str], list[tuple[int, int]]] = {}
    named: set[tuple[int, str]] = set()
    for position in positions:
        place = (position.line, position.value)
        if (position.start, position.end) in joined:
            suffixed.setdefault(place, set()).add("token_not_found")
        elif (position.start, position.end) in names:
            named.add(place)
        else:
            used.setdefault(place, []).append((position.start, position.end))
    return used, named, suffixed


def _swap_text(
    text: str, suffix: str, swaps: list[dict[str, Any]]
) -> tuple[str, list[bool]]:
    """Replace each swap at the spans the audit read it from, and nowhere else."""
    spans, *_ = _id_spans(text, suffix)
    edits: dict[tuple[int, int], str] = {}
    applied = []
    for swap in swaps:
        found = spans.get((swap["line"], swap["model"]), [])
        edits.update(dict.fromkeys(found, swap["replacement"]))
        applied.append(bool(found))
    for (start, end), new in sorted(edits.items(), reverse=True):
        text = text[:start] + new + text[end:]
    return text, applied


def _names_kept(
    swaps: list[dict[str, Any]], skipped: list[dict[str, Any]], root: Path
) -> list[dict[str, Any]]:
    """List what no swap edits: a key, comparison or lookup, and each form with a
    suffix. Keep the swaps of the rest, before the contract check.

    One line can hold a use beside either. A file that cannot be read is left to `apply_swaps`.
    """
    read: dict[str, tuple[Any, set[tuple[int, str]], dict[tuple[int, str], Any]]] = {}
    kept = []
    for swap in swaps:
        name = swap["path"]
        if name not in read:
            path = root / name
            try:
                text = path.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                text = ""
            read[name] = _id_spans(text, path.suffix)
        used, named, suffixed = read[name]
        place = (swap["line"], swap["model"])
        reasons = sorted(suffixed.get(place, ()))
        if place in named:
            reasons.insert(0, _NOT_USED)
        skipped.extend(_skip(swap, reason) for reason in reasons)
        if place in used or not reasons:
            kept.append(swap)
    return kept


def apply_swaps(
    root: Path, swaps: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Write the swaps; one that cannot be applied is skipped, never forced."""
    edits = EditBatch()
    result = _stage_swaps(root, swaps, edits)
    edits.publish()
    return result


def _stage_swaps(
    root: Path, swaps: list[dict[str, Any]], edits: EditBatch
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    done: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    by_file: dict[str, list[dict[str, Any]]] = {}
    for swap in swaps:
        by_file.setdefault(swap["path"], []).append(swap)
    for name, items in by_file.items():
        path = root / name
        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            failed.extend({**s, "reason": "unreadable_path"} for s in items)
            continue
        changed, applied = _swap_text(text, path.suffix, items)
        for swap, ok in zip(items, applied, strict=True):
            if ok:
                done.append(swap)
            else:
                failed.append({**swap, "reason": "token_not_found"})
        if changed != text:
            edits.add(path, changed.encode("utf-8"), original=text.encode("utf-8"))
    return done, failed


def _plan_prefix(plan: Plan) -> str:
    """First 8 hex of the plan fingerprint the approval receipt records."""
    return plan_sha256(plan)[:8]


def _usd(value: float) -> str:
    return format(Decimal(str(value)), "f")


def _approval_line(plan: Plan) -> str | None:
    """The comment to copy; none while the plan has no maximum cost."""
    maximum = plan["maximum_estimated_cost_usd"]
    if maximum is None:
        return None
    return (
        f"/llm-preflight approve requests={plan['possible_requests']} "
        f"max-usd={_usd(maximum)} plan={_plan_prefix(plan)}"
    )


def _refuse(reason: str) -> dict[str, Any]:
    return {"state": "refused", "reason": reason}


def check_approval(comment: str, approver: str, url: str, plan: Plan) -> dict[str, Any]:
    """Whether this comment authorizes one run of this plan; never raises."""
    if len(comment.encode("utf-8")) > MAX_COMMENT_BYTES:
        return _refuse("the approval comment is too long")
    found = _APPROVAL.fullmatch(comment.strip())
    if not found:
        return _refuse(
            "the comment is not exactly '/llm-preflight approve requests=N "
            "max-usd=X plan=<8 hex>'"
        )
    if not _LOGIN.fullmatch(approver) or not url.startswith("https://"):
        return _refuse("the approver login or comment URL is invalid")
    requests, usd, prefix = int(found[1]), Decimal(found[2]), found[3]
    return _check_plan_bounds(plan, prefix, requests, usd)


def _check_plan_bounds(
    plan: Plan, prefix: str, requests: int, usd: Decimal
) -> dict[str, Any]:
    if prefix != _plan_prefix(plan):
        return _refuse("the plan changed since the approval line was printed")
    maximum = plan["maximum_estimated_cost_usd"]
    if maximum is None:
        return _refuse("the plan has no maximum cost")
    try:
        covered = requests >= plan["possible_requests"] and usd >= Decimal(str(maximum))
    except InvalidOperation:
        covered = False
    if not covered:
        return _refuse("the approved bounds do not cover the plan")
    return {"state": "approved", "reason": "bounds cover the plan"}


def _contract_gap(
    config: Path | None,
    report: dict[str, Any] | None,
    swaps: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    today: date,
) -> str | None:
    """Why the paid check cannot be offered, or None when the contract is usable."""
    if config is None:
        return "no benchmark config (contract) was given; see `llm-preflight init`"
    if any(item["reason"] == _OVERRIDES for item in skipped):
        return (
            "a contract row has settings the tested candidate does not copy; "
            "change that row by hand"
        )
    if any(item["reason"] == _NOT_COVERED for item in skipped):
        return "some retiring IDs are not covered by the contract"
    return _coverage_gap(report, swaps, today)


def _coverage_gap(
    report: dict[str, Any] | None, swaps: list[dict[str, Any]], today: date
) -> str | None:
    """Check that the candidate plan is bounded and covers every swap."""
    candidate = report["candidate_config"] if report else None
    plan = report["plan"] if report else None
    unneeded = "the contract has no model that needs a replacement"
    if candidate is None:
        return unneeded
    settings = candidate["config"]
    if prompts_only(settings):
        return "the contract has only prompts; add a prompt or profiles"
    if plan is None:
        return unneeded
    if plan["maximum_estimated_cost_usd"] is None:
        reason = (
            planning.unknown_cost_reason(settings, today=today)
            or "a replacement has no bundled price"
        )
        return f"the plan is unbounded: {reason}"
    if any(not swap["covered"] for swap in swaps):
        return "some retiring IDs are not covered by the contract"
    return None


def _row_key(row: dict[str, Any]) -> tuple[str, str, str] | None:
    """A row's own provider, catalog ID and effective route; none if malformed."""
    if not isinstance(model_provider(row), str):
        return None
    return (model_provider(row), catalog_id(row["model"]).lower(), model_route(row))


def _smoked_keys(
    models: list[dict[str, Any]], entries: list[dict[str, Any]]
) -> set[tuple[str, str, str]]:
    """Keys of the contract rows the bounded smoke tests, as `migrate` decides."""
    rows, _ = unique_rows(models, entries)
    keys = (_row_key(models[i]) for i in smoked_rows(models, entries, rows))
    return {key for key in keys if key}


def _replaced_keys(
    models: list[dict[str, Any]], entries: list[dict[str, Any]]
) -> set[tuple[str, str, str]]:
    """Keys of the contract rows whose replacement is already in the config."""
    keys = (
        _row_key(model)
        for model, entry in zip(models, entries, strict=True)
        if entry["outcome"] == "replacement_in_config"
    )
    return {key for key in keys if key}


def _contract_keys(
    config: Path | None, report: dict[str, Any] | None
) -> tuple[set[tuple[str, str, str]], set[tuple[str, str, str]]]:
    """The keys already replaced and the keys smoked; none without a report."""
    if config is None or report is None:
        return set(), set()
    models = _load_config(config)["models"]
    entries = report["models"]
    return _replaced_keys(models, entries), _smoked_keys(models, entries)


def _mark_coverage(
    swaps: list[dict[str, Any]], smoked: set[tuple[str, str, str]]
) -> None:
    """A swap outside the contract is covered when its provider and ID were smoked."""
    covered = {key[:2] for key in smoked}
    for swap in swaps:
        key = (swap["provider"], catalog_id(swap["model"]).lower())
        swap["covered"] = swap.get("covered", False) or key in covered


def _rows_naming(source: Any, model: str) -> list[dict[str, Any]]:
    """Every runnable row (models, aliases, environments) naming `model`."""
    return [
        row
        for row in comparison.file_model_entries(source)
        if isinstance(row, dict)
        and isinstance(row.get("model"), str)
        and row["model"].casefold() == model.casefold()
    ]


def _has_overrides(row: dict[str, Any]) -> bool:
    """A row with a key the candidate does not copy, such as a price."""
    return bool(set(row) - {"model", *COPIED})


def _contract_reason(
    rows: list[dict[str, Any]],
    present: set[tuple[str, str, str]],
    smoked: set[tuple[str, str, str]],
) -> str | None:
    """Why the rows of one swapped literal are left alone, or None to swap them."""
    if any(_has_overrides(row) for row in rows):
        return _OVERRIDES
    keys = [_row_key(row) for row in rows]
    if not rows or any(key not in present | smoked for key in keys):
        return _NOT_COVERED
    return "replacement_in_config" if any(key in present for key in keys) else None


def _config_rows_kept(
    swaps: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    config: Path | None,
    keys: tuple[set[tuple[str, str, str]], set[tuple[str, str, str]]],
    root: Path,
) -> list[dict[str, Any]]:
    """Leave a contract line alone unless every row naming its ID was smoked.

    Rows are found by the literal ID, each under its own provider and route. A
    row already replaced, with keys the candidate does not copy (overrides,
    prices), or the smoke did not test, is not the row the smoke covered.
    """
    if config is None:
        return swaps
    # As written in the file, so environments and unused aliases are seen too.
    source = json.loads(config.read_text(encoding="utf-8"))
    kept = []
    for swap in swaps:
        if (root / swap["path"]).resolve() != config.resolve():
            kept.append(swap)
            continue
        rows = _rows_naming(source, swap["model"])
        reason = _contract_reason(rows, *keys)
        if reason:
            skipped.append(_skip(swap, reason))
        else:
            kept.append(swap | {"covered": True})
    return kept


def _priced_rows(target: Path, model: str) -> bool:
    """Whether a JSON file holds a row naming `model` that carries overrides."""
    try:
        source = json.loads(target.read_text(encoding="utf-8"))
        return any(_has_overrides(row) for row in _rows_naming(source, model))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return False


def _other_configs_kept(
    swaps: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    config: Path | None,
    root: Path,
) -> list[dict[str, Any]]:
    """Leave a priced or overridden row in any other JSON file unchanged.

    The swap would keep the old model's prices on the replacement. The file is
    not the contract, so the skip does not block the verdict.
    """
    own = config.resolve() if config else None
    kept = []
    for swap in swaps:
        target = (root / swap["path"]).resolve()
        if target == own:
            kept.append(swap)
        elif _priced_rows(target, swap["model"]):
            skipped.append(_skip(swap, _CONFIG_OVERRIDES))
        else:
            kept.append(swap)
    return kept


def _uncommitted(root: Path, swaps: list[dict[str, Any]]) -> list[str]:
    """Changed tracked files below root, and files a swap would edit but Git
    does not track and watch here: untracked, ignored, inside a nested
    repository, or marked skip-worktree or assume-unchanged.
    """
    changed = run_git(
        root,
        "diff",
        "--name-only",
        "-z",
        "--relative",
        "--ignore-submodules=all",
        "HEAD",
        "--",
        ".",
    )
    # Asking what is tracked, not what is untracked: `ls-files --others` hides
    # ignored files and everything inside a nested repository.
    # `diff` hides edits to a skip-worktree (tag S) or assume-unchanged
    # (lowercase tag) file, so only tag H counts.
    listed = run_git(root, "ls-files", "-v", "-z", "--cached").stdout.split("\0")
    tracked = {display_path(entry[2:]) for entry in listed if entry.startswith("H ")}
    untracked = sorted({swap["path"] for swap in swaps} - tracked)
    names = [name for name in changed.stdout.split("\0") if name]
    return [name for name in names if not _is_lfs_content(root, name)] + untracked


def _is_lfs_content(root: Path, name: str) -> bool:
    """Whether the file is exactly what its committed Git LFS pointer names.

    With filters off, Git compares the file with the pointer and lists it as
    changed. No filter runs here either.
    """
    blob = run_git(root, "show", f"HEAD:./{name}", check=False)
    pointer = _LFS_POINTER.fullmatch(blob.stdout)
    path = root / name
    if not pointer or path.is_symlink() or not path.is_file():
        return False
    if path.stat().st_size != int(pointer[2]):
        return False
    return file_sha256(path) == pointer[1]


def _require_committed(root: Path, swaps: list[dict[str, Any]]) -> None:
    """Refuse to edit over work Git could not restore. Outside Git, proceed."""
    resolved = root.resolve()
    if not any((place / ".git").exists() for place in (resolved, *resolved.parents)):
        return
    try:
        names = _uncommitted(resolved, swaps)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise ValueError(
            "Git could not compare --source with HEAD (no commit yet?), so it may "
            "hold uncommitted changes; commit them or pass --allow-dirty"
        ) from exc
    if not names:
        return
    shown = ", ".join(
        redaction.printable(display_path(name)) for name in names[:_SHOWN_PATHS]
    )
    hidden = len(names) - _SHOWN_PATHS
    more = f" and {hidden} more" if hidden > 0 else ""
    raise ValueError(
        f"--source has uncommitted changes, or files Git does not track or "
        f"watch (untracked, ignored, skip-worktree or assume-unchanged): "
        f"{shown}{more}; commit or unmark them, or pass --allow-dirty"
    )


def _tested_ref(root: Path) -> str | None:
    try:
        return run_git(root, "rev-parse", "HEAD").stdout.strip() or None
    except (OSError, ValueError, subprocess.CalledProcessError):
        return None


def _plan_summary(plan: Plan | None) -> dict[str, Any] | None:
    if plan is None:
        return None
    return {
        key: plan[key]
        for key in (
            "requests",
            "possible_requests",
            "estimated_cost_usd",
            "maximum_estimated_cost_usd",
        )
    }


def _decide(
    gap: str | None, report: dict[str, Any] | None, ran: bool
) -> tuple[str, str]:
    if gap:
        return "inconclusive", gap
    if ran and report and report["smoke"]:
        smoke = report["smoke"]
        return smoke["state"], smoke["reason"] or "the bounded smoke finished"
    return "inconclusive", "paid check not approved"


def _calls_after(
    sites: list[dict[str, Any]],
    read: list[Any],
    swaps: list[dict[str, Any]],
    today: date,
) -> list[dict[str, Any]]:
    """The calls that use a model swapped in their own file."""
    by_file: dict[str, set[tuple[str, str]]] = {}
    for swap in swaps:
        key = model_key(swap["provider"], swap["model"], today)
        by_file.setdefault(swap["path"], set()).add(key)
    return [
        site
        for site, call in zip(sites, read, strict=True)
        if using([site], [call], by_file.get(site["path"], set()), today)
    ]


def _calls_note(
    audit: AuditReport,
    read: list[Any],
    calls: list[dict[str, Any]],
    swaps: list[dict[str, Any]],
    contract: Path | None,
    root: Path,
    today: date,
) -> str | None:
    """What the call table cannot hold of the swaps made."""
    if not swaps:
        return None
    places = [
        (
            swap["path"],
            swap["line"],
            model_key(swap["provider"], swap["model"], today)[1],
        )
        for swap in swaps
        # The contract names its models without calling them.
        if contract is None or (root / swap["path"]).resolve() != contract.resolve()
    ]
    return unplaced_note(
        audit,
        read,
        {swap["provider"] for swap in swaps},
        uncovered(places, audit, read, calls, today),
    )


def _cell(text: str) -> str:
    """Text from the scanned repository, kept inside one table cell."""
    return str(redaction.printable(text)).replace("|", "\\|").replace("`", "'")


def _call_table(sites: list[dict[str, Any]], note: str | None) -> list[str]:
    breaking = [
        (site, finding)
        for site in sites
        for finding in site["findings"]
        if finding["effect"] == "breaks"
    ]
    lines = []
    if breaking:
        lines += [
            "**Calls that still break after this swap**",
            "",
            "| Call | Rule | Change | Source |",
            "|---|---|---|---|",
        ]
        lines += [
            f"| `{_cell(site['path'])}:{site['line']}` | {finding['rule']} "
            f"({finding['field']}) | {finding['fix']} | {finding['source_url']} |"
            for site, finding in breaking[:_CALL_ROWS]
        ]
        if (hidden := len(breaking) - _CALL_ROWS) > 0:
            lines += ["", f"{hidden} more: run `llm-preflight --audit-source . --all`."]
        lines.append("")
    if review := sum(site["result"] == "needs_review" for site in sites):
        calls = (
            "call with a swapped model needs"
            if review == 1
            else ("calls with a swapped model need")
        )
        advice = "run `llm-preflight --audit-source . --all`."
        lines += [f"{review} other {calls} review: {advice}", ""]
    if note:
        lines += [note, ""]
    return lines


def build_body(result: dict[str, Any]) -> str:
    """The pull request body, rendered from the result dict only."""
    lines = [f"**Verdict: {result['decision']}** ({result['reason']})", ""]
    lines += _call_table(result["call_sites"], result["call_sites_note"])
    lines += ["| Path | Old | New | Retires | Source |", "|---|---|---|---|---|"]
    for swap in result["swaps"]:
        note = "" if swap["covered"] else " (not covered by the contract)"
        if swap.get("replacement_status") == "unknown":
            note = f" not verified: no retirement row{note}"
        lines.append(
            f"| `{_cell(swap['path'])}:{swap['line']}` | `{_cell(swap['model'])}` | "
            f"`{_cell(swap['replacement'])}`{note} | "
            f"{swap['retirement_date'] or 'n/a'} | {_cell(str(swap['source_url']))} |"
        )
    if result["skipped"]:
        lines += ["", "Not changed:"]
        lines += [
            f"- `{_cell(item['path'])}:{item['line']}` "
            f"`{_cell(str(item['model']))}`: {item['reason']}"
            for item in result["skipped"]
        ]
        if any(item["reason"] == _NOT_USED for item in result["skipped"]):
            lines += [
                "",
                (
                    f"`{_NOT_USED}`: these places name the old model as a key, "
                    "comparison or lookup; add the new model there if the code "
                    "needs it."
                ),
            ]
    plan = result["plan"]
    if plan:
        cost = plan["maximum_estimated_cost_usd"]
        lines += [
            "",
            (
                f"Plan: {plan['possible_requests']} requests at most, estimated "
                f"{plan['estimated_cost_usd']} USD, maximum "
                f"{'unbounded' if cost is None else cost} USD."
            ),
        ]
    if result["approval_line"] and result["stage"] != "run":
        lines += [
            "",
            "To run the one paid check, a repository member comments exactly:",
            "",
            f"`{result['approval_line']}`",
        ]
    if result["stage"] == "run":
        lines += [
            "",
            (
                f"Paid requests made: {result['paid_requests_made']}. "
                f"Tested default-branch commit: {result['tested_ref'] or 'unknown'}."
            ),
        ]
    return redact_except_locales("\n".join(lines) + "\n")


def _prepare_report(
    config: Path,
    candidate: Path,
    today: date,
    plan_for: Callable[[Path], Plan],
    edits: EditBatch,
) -> dict[str, Any]:
    """Plan beside the config without publishing the candidate ahead of the edits."""
    check_output(config, candidate, replace=True)
    with tempfile.NamedTemporaryFile(dir=config.parent, suffix=".json") as temp:
        path = Path(temp.name)
        report = build_report(
            config, today, output=path, replace=True, plan_for=plan_for
        )
        if report["candidate_config"] is not None:
            edits.add(candidate, path.read_bytes(), private=True)
    return report


def run(
    *,
    root: Path,
    config: Path | None,
    today: date,
    plan_for: Callable[[Path], Plan],
    smoke_for: Callable[[Path], dict[str, Any]],
    approval: tuple[str, str, str] | None = None,
    allow_dirty: bool = False,
    body: Path | None = None,
) -> dict[str, Any]:
    """One retirement fix. `approval` is (comment, approver, comment URL).

    Without it nothing is spent and the tree is edited. With it the tree is not
    edited: the comment is checked against the plan rebuilt now, and only a valid
    one runs the smoke once.
    """
    if not root.is_dir():
        raise ValueError(f"--source must be a directory: {root}")
    candidate = config.parent / CANDIDATE_NAME if config else None
    protected = {candidate.resolve()} if candidate else set()
    # Read before any edit, so it describes the calls as they were found.
    audit, read = scan_source(root, today)
    swaps, skipped = collect_swaps(root, today, protected, audit["references"])
    swaps = _other_configs_kept(swaps, skipped, config, root)
    swaps = _names_kept(swaps, skipped, root)
    edits = EditBatch()
    if swaps and not approval and not allow_dirty:
        _require_committed(root, swaps)
    report = None
    if config and candidate and swaps and not approval:
        report = _prepare_report(config, candidate, today, plan_for, edits)
    elif config and swaps:
        report = build_report(
            config, today, output=candidate, replace=True, plan_for=plan_for
        )
    keys = _contract_keys(config, report)
    if report:
        swaps = _config_rows_kept(swaps, skipped, config, keys, root)
    _mark_coverage(swaps, keys[1])
    blocked = any(item["reason"] in _BLOCKING for item in skipped)
    gap = _contract_gap(config, report, swaps, skipped, today)
    plan = report["plan"] if report else None
    line = None if gap or plan is None else _approval_line(plan)
    state: dict[str, Any] = {"state": "missing"}
    ran = False
    if approval and (swaps or blocked):
        state = (
            check_approval(*approval, plan)
            if plan is not None and not gap
            else _refuse(gap or "no plan could be built")
        )
        if state["state"] == "approved" and config and candidate and plan:
            with _approval_receipt(approval, plan) as receipt:
                report = build_report(
                    config,
                    today,
                    output=candidate,
                    plan_for=plan_for,
                    run=True,
                    receipt=receipt,
                    smoke_for=smoke_for,
                )
            state = report["approval"]
            ran = state["state"] == "recorded"
            if not ran:
                state = _refuse(state["reason"])
    elif not approval and swaps:
        done, failed = _stage_swaps(root, swaps, edits)
        swaps, skipped = done, skipped + failed
    stage = "run" if ran else "refused" if state["state"] == "refused" else "prepared"
    decision, reason = (
        _decide(gap, report, ran)
        if swaps or blocked
        else ("none", "nothing to replace")
    )
    ref = _tested_ref(root) if ran else None
    result = _result(
        stage, decision, reason, swaps, skipped, plan, line, state, report, ref
    )
    calls = _calls_after(audit["call_sites"], read, swaps, today)
    note = _calls_note(audit, read, calls, swaps, config, root, today)
    result.update(call_sites=_redact_places(calls), call_sites_note=note)
    if body and not approval and result["pr"]:
        edits.add(body, build_body(result).encode("utf-8"))
    edits.publish()
    return result


@contextmanager
def _approval_receipt(approval: tuple[str, str, str], plan: Plan) -> Iterator[Path]:
    """Write the 15-minute receipt for the plan the comment was checked against.

    `migrate` rebuilds the plan and compares it to the receipt, so a plan that
    changed since the check ends in `mismatch` and no request.
    """
    _, approver, url = approval
    workdir = Path(tempfile.mkdtemp(prefix="llm-preflight-approval-"))
    try:
        path = workdir / "receipt.json"
        expiry = clock.now_utc() + timedelta(minutes=RECEIPT_MINUTES)
        receipt = create_approval_receipt(
            plan, note=f"{approver} {url}", expires_at=expiry.isoformat()
        )
        write_approval_receipt(path, receipt, replace=False)
        yield path
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _result(
    stage: str,
    decision: str,
    reason: str,
    swaps: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    plan: Plan | None,
    line: str | None,
    approval: dict[str, Any],
    report: dict[str, Any] | None,
    tested_ref: str | None,
) -> dict[str, Any]:
    draft = decision != "pass"
    result = {
        "schema_version": SCHEMA_VERSION,
        "kind": "retirement-pr",
        "decision": decision,
        "reason": reason,
        "stage": stage,
        "swaps": swaps,
        "skipped": skipped,
        "plan": _plan_summary(plan),
        "approval_line": line,
        "approval": {"state": approval["state"], "reason": approval.get("reason")},
        "pr": None
        if decision == "none"
        else {
            "branch": BRANCH,
            "title": TITLE,
            "draft": draft,
        },
        "paid_requests_made": report["paid_requests_made"] if report else 0,
        "tested_ref": tested_ref,
        "warnings": report["warnings"] if report else [],
    }
    redacted: dict[str, Any] = redact_secrets(result)
    places = {"swaps": _redact_places(swaps), "skipped": _redact_places(skipped)}
    return redacted | places


def exit_status(result: dict[str, Any]) -> int:
    """2 for a refused approval; after a paid check, like `migrate --run`."""
    if result["stage"] == "refused":
        return 2
    return exit_code(result["decision"], False, result["stage"] == "run")
