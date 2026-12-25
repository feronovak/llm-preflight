from __future__ import annotations

import os
import re
import stat

# Only CalledProcessError is used; run_git starts Git.
import subprocess  # nosec B404
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import constants, retirements
from .call_sites import (
    Call,
    changed_outside,
    chosen_model,
    judge,
    read_calls,
    with_evidence,
)
from .git import run_git, unopened_directories
from .model_data import active, active_label
from .model_positions import Position, bundled_ids, scan_positions
from .pricing import PUBLIC_PRICING, has_public_price
from .redaction import redact_secrets
from .retirements import (
    output_fields,
    retirement_verdict,
    snapshot_summary,
    today_utc,
    unique_next_commands,
    worst_decision,
)

_RETIREMENT_FINDINGS = {"retired", "retiring", "stale", "alias_unmapped"}
_CONFIDENCE = "limited_static_pricing_and_retirement"
_NOTES = [
    "Model IDs are read where code or config names a model: keys with model as a word, Python model arguments, assignments and defaults, and known SDK calls. Elsewhere only known family names are reported. Models built at run time and skipped values are counted, not verified; shell text and JavaScript variables are not followed. A model is named only when the bundled tables or your overlay hold it; any other has `model: null`, with its file and line.",
    "Pricing unknown means the bundled static pricing table has no matching entry; it is advisory, not a catalog verdict.",
    "Retirement verdicts come from the bundled snapshot of the official Anthropic, OpenAI and selected Gemini deprecation and model pages, of Meta's Contributor-mode removals and of MiniMax's retired and Mistral's deprecated and retired models, for text-generation models; unknown means no row and is not a verdict. An alias takes a dated row's verdict only for Anthropic and only when every dated row it could mean agrees; any other alias of a dated row is reported as alias_unmapped.",
    "A models data file replaces rows of that snapshot. When `models_data` is not null, report it, every model whose `bundled_status` is `retired` or `retiring` (the bundled row says so and the file replaced it) and every model with `data_source` `overlay` and no `bundled_status`.",
]

SOURCE_SUFFIXES = {
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
}
SKIP_PARTS = {".git", ".venv", "venv", "node_modules", "__pycache__", "results"}
_GIT_REASON_LIMIT = 120


_PREFIX_PROVIDERS = {
    "openai": "openai",
    "anthropic": "anthropic",
    "google": "gemini",
    "gemini": "gemini",
    "xai": "xai",
    "x-ai": "xai",
    "deepseek": "deepseek",
    "qwen": "qwen",
    "alibaba": "qwen",
    "typesafe": "typesafe",
    "z-ai": "zai",
    "zai": "zai",
    "moonshot": "moonshot",
    "minimax": "minimax",
    "mistral": "mistral",
    "meta": "meta",
    "cohere": "cohere",
}
# The only text before a bundled ID that is printed with it.
_ROUTE_WORDS = {"openrouter", "models", *_PREFIX_PROVIDERS}


def _provider_for(model: str) -> str | None:
    if model.casefold().startswith("openrouter/"):
        return "openrouter"
    prefix, separator, _ = model.partition("/")
    if separator and prefix.casefold() in _PREFIX_PROVIDERS:
        return _PREFIX_PROVIDERS[prefix.casefold()]
    # Another route (`azure/`, `vertex_ai/`) follows dates of its own.
    if separator and prefix.casefold() != "models":
        return None
    lowered = model.rsplit("/", 1)[-1].casefold()
    if lowered.startswith("kimi-"):
        return "moonshot"
    if lowered.startswith("minimax-m"):
        return "minimax"
    if lowered.startswith("muse-"):
        return "meta"
    if lowered.startswith("mistral-large-"):
        return "mistral"
    if lowered.startswith("command-a-plus-"):
        return "cohere"
    if lowered.startswith("gpt-") or re.match(r"^o[1-9](?:-|$)", lowered):
        return "openai"
    if lowered.startswith("claude-"):
        return "anthropic"
    if lowered.startswith("gemini-"):
        return "gemini"
    if lowered.startswith("grok-"):
        return "xai"
    if lowered.startswith("deepseek-"):
        return "deepseek"
    if lowered.startswith("qwen"):
        return "qwen"
    if lowered.startswith("glm-"):
        return "zai"
    if lowered.startswith("jev-"):
        return "typesafe"
    return None


def _is_finding(item: dict[str, Any]) -> bool:
    return (
        item["status"] != "pricing_known"
        or item["retirement"]["status"] in _RETIREMENT_FINDINGS
    )


def _summary_fields(references: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "findings": [item for item in references if _is_finding(item)],
        "ok": True,
        "decision": worst_decision(
            item["retirement"]["decision"] for item in references
        ),
        "next_commands": unique_next_commands(
            item["retirement"] for item in references
        ),
        "retirement_snapshot": snapshot_summary(),
        "confidence": _CONFIDENCE,
        "notes": list(_NOTES),
        "models_data": active_label(),
    }


def display_path(path: Path | str) -> str:
    """A file system or Git path as UTF-8 text; bytes that are not UTF-8 become
    backslash escapes, since a lone surrogate is invalid in JSON output."""
    return os.fsencode(path).decode("utf-8", "backslashreplace")


def audit_source(
    path: Path, today: date | None = None, to: str | None = None
) -> dict[str, Any]:
    """Find literal model IDs without importing project code or contacting providers.

    `to` is a model to judge every call of its provider against.
    """
    return scan_source(path, today, to)[0]


def scan_source(
    path: Path, today: date | None = None, to: str | None = None
) -> tuple[dict[str, Any], list[Call]]:
    """The audit, and the calls its `call_sites` were judged from, in that order."""
    current = today or today_utc()
    routes = frozenset(_ROUTE_WORDS)
    chosen = None if to is None else chosen_model(to, current, _provider_for, routes)
    root = path.resolve()
    if not root.exists():
        raise ValueError(f"audit source path does not exist: {path}")
    files, unlisted, file_selection, file_selection_reason = project_files(root)
    references: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    python: list[tuple[str, str, list[Call]]] = []  # path, text, calls
    unreadable = 0
    unparsed = 0
    for file_path in files:
        # One file that is not UTF-8 or may not be read leaves the rest audited.
        try:
            text = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            unreadable += 1
            continue
        shown = display_path(
            file_path.relative_to(root) if root.is_dir() else file_path
        )
        found, built = _scan_text(text, file_path.suffix, shown, current)
        references.extend(found)
        unresolved.extend(built)
        if file_path.suffix.casefold() == ".py":
            made = read_calls(text, shown, _provider_for)
            unparsed += made is None
            python.append((shown, text, made or []))
    calls = with_evidence(
        _calls_as_changed(python, root.name),
        references,
        (text for _, text, _ in python),
    )
    scanned = len(files) - unreadable
    unreadable += unlisted  # a folder that cannot be listed may hold anything
    summary = _summary_fields(references)
    if not scanned:
        # A scan that read no file has no evidence; unknown is never a pass.
        summary["decision"] = "inconclusive"
    elif unreadable:
        # A file the scan could not read may name anything.
        summary["decision"] = worst_decision([summary["decision"], "inconclusive"])
    audit = {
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
            bundled_ids() | _overlay_ids(),
            unparsed,
            routes,
            chosen,
        ),
        **summary,
    }
    return audit, calls


def _calls_as_changed(
    python: list[tuple[str, str, list[Call]]], root: str
) -> list[Call]:
    """The calls of every file, read again where another file changes a constant."""
    calls = [call for _, _, made in python for call in made]
    changed = changed_outside(calls, {path: text for path, text, _ in python}, root)
    if not changed:
        return calls
    return [
        call
        for path, text, made in python
        for call in (
            read_calls(text, path, _provider_for, changed[path]) or []
            if path in changed
            else made
        )
    ]


def project_files(root: Path) -> tuple[list[Path], int, str, str | None]:
    """Source files under root, the number of folders that could not be listed,
    how the files were selected, and why Git was not used."""
    if root.is_file():
        return [root], 0, "file", None
    listed = _git_files(root)
    reason: str | None = None
    if isinstance(listed, str):
        file_selection, reason = "filesystem", listed
        selected, unlisted = _walk(root)
    else:
        file_selection = "git"
        selected, unlisted = listed
    # The skip list applies to tracked files too, so Git selection removes only
    # ignored files. It matches below root only: a project inside a directory
    # named results is still read. A symlink may point anywhere; only files
    # that resolve inside root are read.
    files = sorted(
        candidate
        for candidate in selected
        if candidate.suffix.casefold() in SOURCE_SUFFIXES
        and not any(part in SKIP_PARTS for part in candidate.relative_to(root).parts)
        and _may_be_file(candidate)
        and _is_audited(candidate, root)
    )
    closed = {
        folder
        for folder in unlisted
        if not any(part in SKIP_PARTS for part in folder.relative_to(root).parts)
    }
    return files, len(closed), file_selection, reason


def _walk(root: Path) -> tuple[list[Path], list[Path]]:
    """The files under root outside skipped folders, and the folders that could
    not be listed."""
    files: list[Path] = []
    unlisted: list[Path] = []

    def failed(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):  # removed during the walk
            unlisted.append(Path(error.filename))

    for folder, folders, names in os.walk(root, onerror=failed):
        folders[:] = [name for name in folders if name not in SKIP_PARTS]
        files.extend(Path(folder, name) for name in names)
    return files, unlisted


def _may_be_file(path: Path) -> bool:
    """False only when path is known not to be a regular file."""
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True  # selected, then counted as unreadable


def _is_audited(path: Path, root: Path) -> bool:
    """Whether a selected file is inside root and is not models data."""
    try:
        return path.resolve().is_relative_to(root) and not _is_models_data(path)
    except RuntimeError:  # a symlink loop, before Python 3.13
        return True  # selected, then counted as unreadable


def _is_models_data(path: Path) -> bool:
    """A models data file names the IDs it describes; they are not references."""
    if (
        path.parts[-len(constants.DEFAULT_OVERLAY.parts) :]
        == constants.DEFAULT_OVERLAY.parts
    ):
        return True
    overlay = active()
    return overlay is not None and path.resolve() == overlay.path


def _git_files(root: Path) -> tuple[list[Path], list[Path]] | str:
    """Tracked and unignored files under root with the folders that could not be
    listed, or why Git cannot select them."""
    try:
        prefix = run_git(root, "rev-parse", "--show-prefix").stdout.strip()
        # Below the top of a work tree an ignored root lists no file at all, as
        # for a project kept inside a dotfiles repository that ignores "*".
        if prefix:
            ignored = run_git(root, "check-ignore", "-q", ".", check=False)
            if ignored.returncode == 0:
                return "the path is ignored by its enclosing git repository"
        paths: list[str] = []
        warnings = ""
        # Submodule files are tracked by their own repository; --others cannot
        # recurse, so untracked files are listed by a second call.
        for arguments in (
            ["--cached", "--recurse-submodules"],
            ["--others", "--exclude-standard"],
        ):
            listed = run_git(root, "ls-files", "-z", *arguments, untranslated=True)
            paths.extend(item for item in listed.stdout.split("\0") if item)
            warnings += listed.stderr
    except FileNotFoundError:
        return "git is not installed"
    except OSError:
        return "git could not be started"
    except subprocess.CalledProcessError as exc:
        return f"git could not list files: {_git_failure(exc.stderr, exc.returncode)}"
    except ValueError as exc:
        return f"git could not list files: {exc}"
    files: list[Path] = []
    # Git also warns about settings files it cannot open, which hide no source.
    # It names folders from the top of the work tree, not from root.
    unlisted = [
        root / folder.removeprefix(prefix)
        for folder in unopened_directories(warnings, other_is_root=False)
    ]
    for item in dict.fromkeys(paths):
        relative = Path(item)
        if relative.is_absolute() or ".." in relative.parts:
            continue
        # --others reports an untracked nested repository as "dir/" without
        # its files; those are selected as the filesystem walk selects them.
        if item.endswith("/"):
            nested, closed = _walk(root / relative)
            files.extend(nested)
            unlisted.extend(closed)
        else:
            files.append(root / relative)
    return files, unlisted


def _git_failure(stderr: str | None, returncode: int) -> str:
    """Git's first error line: printable, without secrets, capped in length."""
    lines = [line for line in (stderr or "").splitlines() if line.strip()]
    if not lines:
        return f"exit status {returncode}"
    printable = "".join(character for character in lines[0] if character.isprintable())
    line = redact_secrets(printable.strip().removeprefix("fatal: "))
    if len(line) > _GIT_REASON_LIMIT:
        line = line[: _GIT_REASON_LIMIT - 1] + "…"
    return str(line)


def audit_source_text(
    path: Path, text: str, today: date | None = None
) -> dict[str, Any]:
    """Find literal model IDs in supplied source text without writing it to disk."""
    references, unresolved = _scan_text(
        text, path.suffix, display_path(path), today or today_utc()
    )
    return {
        "root": display_path(path),
        "network_accessed": False,
        "files_scanned": 1,
        "references": references,
        "coverage": _coverage(references, unresolved),
        "unresolved": unresolved,
        **_summary_fields(references),
    }


def _providers_holding(model: str, *tables: Any) -> set[str]:
    return {
        provider
        for table in tables
        for provider, catalog_model in table
        if catalog_model.casefold() == model.casefold()
        and provider not in {"bedrock", "foundry"}
    }


@lru_cache(maxsize=1024)  # it reads every table: once per ID and file
def _row_provider(model: str) -> str | None:
    """The one provider with a row for this whole ID, in any case.

    The bundled tables decide; overlay rows decide only for an ID they do not
    hold, so another provider's overlay row cannot remove a bundled verdict.
    Bedrock and Foundry are left out: their rows depend on a route the source
    does not name, so such an ID stays unknown.
    """
    providers = _providers_holding(
        model, PUBLIC_PRICING, retirements.PUBLIC_RETIREMENTS
    )
    overlay = active()
    if not providers and overlay is not None:
        providers = _providers_holding(model, overlay.prices, overlay.retirements)
    return providers.pop() if len(providers) == 1 else None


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


def _reference(
    position: Position, display_path: str, today: date, listed: frozenset[str]
) -> dict[str, Any]:
    model = position.value
    provider = _provider_for(model)
    # A row for the whole ID outweighs what its prefix suggests.
    by_row = "/" not in model if provider else position.by_position
    if by_row and model.casefold() in listed:
        provider = _row_provider(model) or provider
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
    verdict.update(output_fields(looked_up, model, verdict, today))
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
    text: str, suffix: str, display_path: str, today: date
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The references of one file, and the models it names that are not literal."""
    found: dict[tuple[int, str], Position] = {}
    unresolved = []
    for position in scan_positions(text, suffix):
        if position.kind == "reference":
            # A model ID found twice on one line is one reference.
            found.setdefault((position.line, position.value), position)
        else:
            unresolved.append(
                {
                    "path": display_path,
                    "line": position.line,
                    "kind": position.kind,
                }
            )
    listed = bundled_ids() | _overlay_ids()
    _row_provider.cache_clear()  # the tables and overlay may have changed
    references = [
        _reference(item, display_path, today, listed) for item in found.values()
    ]
    return references, unresolved


def _coverage(
    references: list[dict[str, Any]], unresolved: list[dict[str, Any]]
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
