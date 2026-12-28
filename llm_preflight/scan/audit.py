"""The source audit: every model a project names, with price and retirement."""

from __future__ import annotations

import gc
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from .. import clock, retirements
from ..call_sites import chosen_model, judge
from ..model_data import (
    ROUTE_PROVIDERS,
    active,
    active_label,
    found,
    provider_for,
)
from ..pricing import PUBLIC_PRICING, has_public_price
from ..retirements import (
    output_fields,
    retirement_verdict,
    snapshot_summary,
    strictness,
    unique_next_commands,
    worst_decision,
)
from .calls import Call, imported_providers, read_calls, with_evidence
from .changes import changed_outside, read_again
from .files import display_path, project_files
from .formats import scan_positions
from .positions import Position, bundled_ids
from .python import SourceFile

if TYPE_CHECKING:
    from ..shapes import AuditFacts, AuditReference, AuditReport, AuditSummary

_RETIREMENT_FINDINGS = {"retired", "retiring", "stale", "alias_unmapped"}
_CONFIDENCE = "limited_static_pricing_and_retirement"
_NOTES = [
    "Model IDs are read where code or config names a model: keys with model as a word, Python model arguments, assignments and defaults, and known SDK calls. Elsewhere only bundled IDs and known family names are reported. Models built at run time and skipped values are counted, not verified; shell text and JavaScript variables are not followed. A model is named only when the bundled tables or your overlay hold it; any other has `model: null`, with its file and line.",
    "Pricing unknown means the bundled static pricing table has no matching entry; it is advisory, not a catalog verdict.",
    "Retirement verdicts come from the bundled snapshot of the official Anthropic, OpenAI and selected Gemini deprecation and model pages, of Meta's Contributor-mode removals and of MiniMax's retired and Mistral's deprecated and retired models, for text-generation models; unknown means no row and is not a verdict. An alias takes a dated row's verdict only for Anthropic and only when every dated row it could mean agrees; any other alias of a dated row is reported as alias_unmapped.",
    "A models data file replaces rows of that snapshot. When `models_data` is not null, report it, every model whose `bundled_status` is `retired` or `retiring` (the bundled row says so and the file replaced it) and every model with `data_source` `overlay` and no `bundled_status`, and every call with `bundled` (it breaks by the bundled data alone).",
]
# The only text before a bundled ID that is printed with it.
_ROUTE_WORDS = {"openrouter", "models", *ROUTE_PROVIDERS}
# What follows an ID that Vertex AI dates itself.
VERTEX_DATE = re.compile(r"@[0-9]{8}(?![0-9])")
# Larger files are not read, to bound memory; lock files are often over 1 MiB.
_PYTHON_BYTES = 2 * 1024 * 1024
_FILE_BYTES = 16 * 1024 * 1024


def _is_finding(item: AuditReference) -> bool:
    return (
        item["status"] != "pricing_known"
        or item["retirement"]["status"] in _RETIREMENT_FINDINGS
    )


def _decision(references: list[AuditReference], unread: bool) -> str:
    decision = worst_decision(item["retirement"]["decision"] for item in references)
    unknown = sum(item["retirement"]["status"] == "unknown" for item in references)
    if decision == "pass" and unknown > len(references) - unknown:
        decision = "none"  # too little was verified to call the project a pass
    # A file the scan did not read may name anything, so it is never a pass.
    return worst_decision([decision, "inconclusive"]) if unread else decision


def _summary_fields(
    references: list[AuditReference], unread: bool = False
) -> AuditSummary:
    decision = _decision(references, unread)
    return {
        "findings": [item for item in references if _is_finding(item)],
        "ok": decision == "pass",
        "decision": decision,
        "next_commands": unique_next_commands(
            item["retirement"] for item in references
        ),
        "retirement_snapshot": snapshot_summary(),
        "confidence": _CONFIDENCE,
        "notes": list(_NOTES),
        "models_data": active_label(),
    }


def audit_source(
    path: Path, today: date | None = None, to: str | None = None
) -> AuditReport:
    """Find literal model IDs without importing project code or contacting providers.

    `to` is a model to judge every call of its provider against.
    """
    return scan_source(path, today, to)[0]


@contextmanager
def _collector_paused() -> Iterator[None]:
    """A scan makes millions of nodes and no cycles: collecting is wasted CPU.

    Without the pause the scan of litellm @ 295a1f19 is 10% slower.
    """
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


@_collector_paused()
def scan_source(
    path: Path, today: date | None = None, to: str | None = None
) -> tuple[AuditReport, list[Call]]:
    """The audit, and the calls its `call_sites` were judged from, in that order."""
    current = today or clock.today_utc()
    routes = frozenset(_ROUTE_WORDS)
    chosen = None if to is None else chosen_model(to, current, routes)
    root = path.resolve()
    if not root.exists():
        raise ValueError(f"audit source path does not exist: {path}")
    files, unlisted, file_selection, file_selection_reason = project_files(root)
    references: list[AuditReference] = []
    unresolved: list[dict[str, Any]] = []
    python: list[tuple[str, Path, list[Call]]] = []  # path shown, file, calls
    imported: set[str] = set()  # the providers whose SDK a file imports
    listed = bundled_ids() | _overlay_ids()
    unreadable = 0
    unparsed = 0
    for file_path in files:
        # One file too large, not UTF-8 or not readable leaves the rest audited.
        python_file = file_path.suffix.casefold() == ".py"
        limit = _PYTHON_BYTES if python_file else _FILE_BYTES
        try:
            if file_path.stat().st_size > limit:
                raise OSError("over the size limit")
            text = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            unreadable += 1
            continue
        shown = display_path(
            file_path.relative_to(root) if root.is_dir() else file_path
        )
        source = SourceFile(text)
        found, built = _scan_text(source, file_path.suffix, shown, current, listed)
        references.extend(found)
        unresolved.extend(built)
        if python_file:
            made = read_calls(source, shown)
            unparsed += made is None
            python.append((shown, file_path, made or []))
            imported |= imported_providers(source, imported)
    calls = with_evidence(_calls_as_changed(python, root.name), references, imported)
    scanned = len(files) - unreadable
    unreadable += unlisted  # a folder that cannot be listed may hold anything
    # A scan that read no file has no evidence either.
    summary = _summary_fields(references, unread=not scanned or bool(unreadable))
    audit: AuditReport = {
        "root": display_path(root),
        "network_accessed": False,
        "files_scanned": scanned,
        "file_selection": file_selection,
        "file_selection_reason": file_selection_reason,
        "files_unreadable": unreadable,
        "references": references,
        "coverage": _coverage(references, unresolved),
        "unresolved": unresolved,
        # Advisory: call sites never change the decision.
        **judge(
            calls,
            references,
            current,
            listed,
            unparsed,
            routes,
            chosen,
        ),
        **summary,
    }
    return audit, calls


def _calls_as_changed(
    python: list[tuple[str, Path, list[Call]]], root: str
) -> list[Call]:
    """The calls of every file, read again where another file changes a constant."""
    calls = [call for _, _, made in python for call in made]
    changed = changed_outside(calls, {path: file for path, file, _ in python}, root)
    if not changed:
        return calls
    found: list[Call] = []
    for path, file, made in python:
        text = read_again(file) if path in changed else None
        again = None
        if text is not None:
            again = read_calls(SourceFile(text), path, changed[path])
        # A file gone or broken since its first read keeps what that one found.
        found += made if again is None else again
    return found


def audit_source_text(path: Path, text: str, today: date | None = None) -> AuditReport:
    """Find literal model IDs in supplied source text without writing it to disk."""
    references, unresolved = _scan_text(
        SourceFile(text),
        path.suffix,
        display_path(path),
        today or clock.today_utc(),
        bundled_ids() | _overlay_ids(),
    )
    facts: AuditFacts = {
        "root": display_path(path),
        "network_accessed": False,
        "files_scanned": 1,
        "references": references,
        "coverage": _coverage(references, unresolved),
        "unresolved": unresolved,
        **_summary_fields(references),
    }
    return cast("AuditReport", facts)


def _providers_holding(model: str, *tables: Any) -> set[str]:
    return {
        provider
        for table in tables
        for provider, catalog_model in table
        if catalog_model.casefold() == model.casefold()
        and provider not in {"bedrock", "foundry"}
    }


def _row_provider(model: str, today: date, prefixed: str | None) -> str | None:
    """The provider with a row for this whole ID, in any case.

    Of those and `prefixed`, the one the ID's prefix names, the one with the
    strictest verdict, `prefixed` among equals: its verdict may come from a
    dated row. With no verdict, the only provider with a row, else None.
    The bundled tables decide; overlay
    rows decide only for an ID they do not hold, so another provider's overlay
    row cannot remove a bundled verdict. A file found by default also leaves an
    alias of `prefixed` to the bundle. Bedrock and Foundry are left out: their
    rows depend on a route the source does not name, so such an ID stays unknown.
    """
    providers = _providers_holding(
        model, PUBLIC_PRICING, retirements.PUBLIC_RETIREMENTS
    )
    overlay = active()
    aliased = found() and prefixed and retirements.bundled_rows(prefixed, model)
    if not providers and not aliased and overlay is not None:
        providers = _providers_holding(model, overlay.prices, overlay.retirements)
    verdicts = {
        provider: retirement_verdict(provider, model, today)
        for provider in sorted(providers | ({prefixed} if prefixed else set()))
    }
    strictest = max(
        (name for name, verdict in verdicts.items() if verdict["decision"] != "none"),
        key=lambda name: (strictness(verdicts[name]), name == prefixed),
        default=None,
    )
    return strictest or (providers.pop() if len(providers) == 1 else None)


def _overlay_ids() -> frozenset[str]:
    """Every ID an overlay row has, case-folded."""
    overlay = active()
    if overlay is None:
        return frozenset()
    return frozenset(
        model.casefold()
        for table in (overlay.prices, overlay.retirements)
        for _, model in table
    )


def _vertex_verdict(verdict: dict[str, Any], model: str) -> dict[str, Any]:
    """For an ID leaving its provider but dated by Vertex AI: no safe row."""
    return {
        "status": "alias_unmapped",
        "decision": "inconclusive",
        "reason": "Vertex AI dated ID; the snapshot holds no Vertex AI dates",
        "next_step": (
            "check the date on Vertex AI; the provider lists the ID before `@` as "
            f"{verdict['status']}"
        ),
        "alias_candidates": [verdict.get("matched_id", model.lower())],
    }


def _reference(
    position: Position,
    display_path: str,
    today: date,
    listed: frozenset[str],
    dated: bool,
) -> AuditReference:
    model = position.value
    provider = provider_for(model)
    # A row for the whole ID outweighs what its prefix suggests.
    by_row = "/" not in model or (provider is None and position.by_position)
    if by_row and model.casefold() in listed:
        provider = _row_provider(model, today, provider) or provider
    *route, catalog_model = model.split("/")
    public_route = all(word.casefold() in _ROUTE_WORDS for word in route)
    looked_up = provider if public_route else None
    key = (looked_up, catalog_model) if looked_up is not None else None
    priced = key is not None and has_public_price(key)
    overlay = active()
    confidence = "unknown"
    if priced:
        overlaid = overlay is not None and key in overlay.prices
        confidence = "user_overlay" if overlaid else "official_snapshot"
    verdict = retirement_verdict(looked_up, model, today)
    if dated and verdict["status"] in {"retired", "retiring"}:
        verdict = _vertex_verdict(verdict, catalog_model)
    verdict.update(output_fields(looked_up, model, verdict, today))
    if dated and verdict.get("bundled_status") in {"retired", "retiring"}:
        # One ID, the bundled row behind it; this marks a Vertex AI date.
        row_id = catalog_model.lower()
        matched = retirements.bundled_alias(str(looked_up), row_id)
        verdict["alias_candidates"] = [matched or row_id]
    # The one place where scanned text can reach a result: only a name the
    # bundled tables or the overlay hold passes, so nothing else is ever printed.
    named = public_route and (
        priced or verdict["status"] != "unknown" or catalog_model.casefold() in listed
    )
    return {
        "path": display_path,
        "line": position.line,
        "provider": provider,
        "model": model if named else None,
        "status": "pricing_known" if priced else "pricing_unknown",
        "confidence": confidence,
        "retirement": verdict,
    }


def _scan_text(
    source: SourceFile,
    suffix: str,
    display_path: str,
    today: date,
    listed: frozenset[str],
) -> tuple[list[AuditReference], list[dict[str, Any]]]:
    """The references of one file, and the models it names that are not literal."""
    found: dict[tuple[int, str], tuple[Position, bool]] = {}
    unresolved: list[dict[str, Any]] = []
    for position in scan_positions(source, suffix):
        if position.kind == "reference":
            # A model ID found twice on one line is one reference, and an
            # undated use of it counts over a dated one.
            key = (position.line, position.value)
            dated = VERTEX_DATE.match(source.text, position.end) is not None
            if key not in found or found[key][1] > dated:
                found[key] = (position, dated)
        else:
            unresolved.append(
                {
                    "path": display_path,
                    "line": position.line,
                    "kind": position.kind,
                }
            )
    judged: dict[tuple[str, bool, bool], AuditReference] = {}
    references: list[AuditReference] = []
    for item, dated in found.values():
        alike = (item.value, item.by_position, dated)
        if alike not in judged:  # judging reads every table
            judged[alike] = _reference(item, display_path, today, listed, dated)
        made = judged[alike]
        verdict = dict(made["retirement"])
        references.append({**made, "line": item.line, "retirement": verdict})
    return references, unresolved


def _coverage(
    references: list[AuditReference], unresolved: list[dict[str, Any]]
) -> dict[str, int]:
    kinds = [item["kind"] for item in unresolved]
    return {
        "found": len(references),
        "unknown": sum(
            item["retirement"]["status"] == "unknown" for item in references
        ),
        "runtime_built": kinds.count("runtime_built"),
        "skipped": kinds.count("skipped"),
    }
