"""Read-only Git change discovery for conservative preflight planning."""

from __future__ import annotations

import re
import stat

# Only CalledProcessError is used; run_git starts Git.
import subprocess  # nosec B404
from bisect import bisect_right
from datetime import date
from pathlib import Path
from typing import Any, NamedTuple

from . import clock
from .git import run_git, unopened_directories
from .redaction import redact_except_locales
from .scan.audit import audit_source_text
from .scan.files import SKIP_PARTS, display_path, is_source
from .scan.positions import line_starts

_REFERENCE = re.compile(r"[A-Za-z0-9._/@^~-]+\Z")
_CONTRACT_SURFACE = re.compile(
    r"\b(?P<field>prompt|system_prompt|validation|json_schema|tools?|tool_choice|"
    r"response_format|provider_options)\b",
    re.IGNORECASE,
)


class _Listing(NamedTuple):
    changed: list[str]
    deleted: list[str]
    staged: set[str]
    # Directories Git could not open: the files in them were not listed.
    unopened: list[str]
    # Deleted paths that were submodules.
    submodules: set[str]


class _Findings:
    """Triggers and unreadable paths gathered while reading changed files."""

    def __init__(self, today: date) -> None:
        # Every file is judged on this date.
        self.today = today
        self.triggers: list[dict[str, Any]] = []
        self.unreadable: list[str] = []

    def unreadable_path(self, shown: str) -> None:
        """Record a path once, however many of its copies could not be read."""
        if shown not in self.unreadable:
            self.unreadable.append(shown)

    def add(self, text: str, relative: str, source: Path, change: str | None) -> None:
        shown = display_path(relative)
        if _not_utf8(text):
            # The audit counts a non-UTF-8 file only when it selects the
            # file. Any other non-UTF-8 file is left uncounted, so a prompt
            # in one is not flagged: an accepted limit, documented. A deleted
            # file's old text is still scanned, as before.
            if _audit_selects(relative, source):
                self.unreadable_path(shown)
                return
            if change != "deleted":
                return
        marker = {"change": change} if change else {}
        audit = audit_source_text(source, text, self.today)
        triggers = [
            {
                "kind": "model_id",
                "path": shown,
                "line": finding["line"],
                "provider": finding["provider"],
                "model": finding["model"],
                "pricing_status": finding["status"],
            }
            for finding in audit["references"]
        ]
        if not triggers:
            surface = _contract_surface_trigger_text(text, shown)
            triggers = [surface] if surface else []
        triggers.extend(_unverified_model_triggers(audit["unresolved"], shown))
        self.triggers.extend({**trigger, **marker} for trigger in triggers)


def git_change_plan(repository: Path, reference: str = "HEAD") -> dict[str, Any]:
    """Report static LLM-integration change signals without provider access."""
    root = _repository_root(repository)
    _validate_reference(reference)
    listing = _changed_files(root, reference)
    found = _Findings(clock.today_utc())
    for item in listing.unopened:
        found.unreadable_path(display_path(item))
    # Git reports a path it cannot lstat as deleted; only a missing path is.
    gone = {item for item in listing.deleted if _may_be_deleted(root / item)}
    # Paths stay as Git listed them for file and Git access, and are displayed
    # as UTF-8 text.
    for relative in listing.changed:
        if relative in listing.deleted and relative not in gone:
            found.unreadable_path(display_path(relative))
            continue
        if relative in gone:
            if relative in listing.submodules:  # it has no text here
                found.unreadable_path(display_path(relative))
            else:
                previous = _git(root, "show", f"{reference}:{relative}").stdout
                found.add(previous, relative, Path(relative), "deleted")
            if not _lstat_succeeds(root / relative):
                continue
        _scan_work_tree(root, relative, relative in listing.staged, found)
    return {
        "schema_version": 1,
        "reference": reference,
        "network_accessed": False,
        "paid_work_authorized": False,
        "changed_files": _shown([display_path(item) for item in listing.changed]),
        "deleted_files": _shown(
            [display_path(item) for item in listing.deleted if item in gone]
        ),
        "files_unreadable": len(found.unreadable),
        "unreadable_files": _shown(found.unreadable),
        "plan_incomplete": bool(found.unreadable),
        "triggers": [
            {**trigger, "path": redact_except_locales(trigger["path"])}
            for trigger in found.triggers
        ],
        "requires_preflight_review": bool(found.triggers or found.unreadable),
        "notes": [
            *([unreadable_note(len(found.unreadable))] if found.unreadable else []),
            "Static findings can miss dynamic model selection; review application changes.",
            "This change plan is no-spend evidence and never authorizes paid work.",
        ],
    }


def _shown(paths: list[str]) -> list[str]:
    """Paths as printed. Masked only here: files are counted by their names."""
    return [redact_except_locales(path) for path in paths]


def _scan_work_tree(root: Path, relative: str, staged: bool, found: _Findings) -> None:
    try:
        path = (root / relative).resolve()
        if root != path and root not in path.parents:
            # Never read outside the repository, and never call it read.
            found.unreadable_path(display_path(relative))
            return
        text = _read_regular(path)
    except (OSError, RuntimeError):
        # Unknown is never "no contract surface": report it. A symlink loop
        # raises RuntimeError from resolve() before Python 3.13.
        found.unreadable_path(display_path(relative))
        return
    if text is not None:
        found.add(text, relative, path, None)
    if staged:
        index = _index_text(root, relative)
        if index is not None and index != text:
            found.add(index, relative, Path(relative), "staged")


def _read_regular(path: Path) -> str | None:
    """The text of a regular file; None when nothing is there to read."""
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return None
        return path.read_text(encoding="utf-8", errors="surrogateescape")
    except (FileNotFoundError, NotADirectoryError):
        return None


def _index_text(root: Path, relative: str) -> str | None:
    completed = run_git(root, "show", f":0:{relative}", check=False)
    return completed.stdout if completed.returncode == 0 else None


def _not_utf8(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _audit_selects(relative: str, source: Path) -> bool:
    """Whether --audit-source would read this file: its suffix and skip list."""
    return is_source(source) and not any(
        part in SKIP_PARTS for part in Path(relative).parts
    )


def _lstat_succeeds(path: Path) -> bool:
    try:
        path.lstat()
    except OSError:
        return False
    return True


def _may_be_deleted(path: Path) -> bool:
    """False only when Git listed path as deleted because it may not be seen."""
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return True


def unreadable_note(count: int) -> str:
    """The incomplete-plan statement shared by JSON notes and CLI text."""
    subject, pronoun = ("1 file", "it") if count == 1 else (f"{count} files", "they")
    return (
        f"Plan incomplete: {subject} could not be read as UTF-8 text; "
        f"{pronoun} may still change a model ID, prompt, schema or tool definition."
    )


def _repository_root(repository: Path) -> Path:
    completed = _git(repository, "rev-parse", "--show-toplevel")
    return Path(completed.stdout.strip()).resolve()


def _validate_reference(reference: str) -> None:
    if (
        not isinstance(reference, str)
        or not reference
        or reference.startswith("-")
        or not _REFERENCE.fullmatch(reference)
    ):
        raise ValueError("Git reference contains unsupported characters")


def _changed_files(root: Path, reference: str) -> _Listing:
    # Looking for edits inside a submodule runs git status there, under the
    # submodule's own configuration. A changed submodule commit is still listed.
    changed = _git(
        root,
        "diff",
        "--name-only",
        "--diff-filter=ACMRD",
        "--ignore-submodules=dirty",
        "-z",
        reference,
        "--",
    )
    deleted = _git(
        root,
        "diff",
        "--raw",
        "--diff-filter=D",
        "--ignore-submodules=dirty",
        "-z",
        reference,
        "--",
    )
    staged = _git(
        root,
        "diff",
        "--cached",
        "--name-only",
        "--diff-filter=ACMRD",
        "--ignore-submodules=dirty",
        "-z",
        reference,
        "--",
    )
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    staged_paths = {Path(item).as_posix() for item in staged.stdout.split("\0") if item}
    paths = [
        Path(item)
        for item in [
            *changed.stdout.split("\0"),
            *staged.stdout.split("\0"),
            *untracked.stdout.split("\0"),
        ]
        if item
    ]
    safe = []
    for path in paths:
        if path.is_absolute() or ".." in path.parts:
            continue
        safe.append(path.as_posix())
    # Each entry is ":<old mode> <new mode> <hashes> D", then its path.
    fields = deleted.stdout.split("\0")
    modes, names = fields[:-1:2], fields[1::2]
    deleted_paths = [Path(item) for item in names]
    submodules = {
        Path(name).as_posix()
        for mode, name in zip(modes, names)
        if mode.startswith(":160000 ")
    }
    safe_deleted = sorted(
        path.as_posix()
        for path in deleted_paths
        if not path.is_absolute() and ".." not in path.parts
    )
    return _Listing(
        sorted(set(safe)),
        safe_deleted,
        {item for item in staged_paths if item in safe},
        unopened_directories(untracked.stderr),
        submodules,
    )


def _unverified_model_triggers(
    unresolved: list[dict[str, Any]], shown: str
) -> list[dict[str, Any]]:
    """One trigger per line and kind for models built at run time or skipped."""
    places = sorted({(item["line"], item["kind"]) for item in unresolved})
    return [{"kind": kind, "path": shown, "line": line} for line, kind in places]


def _contract_surface_trigger_text(
    text: str, relative_path: str
) -> dict[str, Any] | None:
    match = _CONTRACT_SURFACE.search(text)
    if match is None:
        return None
    return {
        "kind": "contract_surface",
        "path": relative_path,
        "line": bisect_right(line_starts(text), match.start()),
        "field": match["field"].casefold(),
    }


def _git(repository: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    try:
        # The Git reference is validated before this call.
        return run_git(repository, *arguments)
    except FileNotFoundError as exc:
        raise ValueError("Git is required for --change-plan") from exc
    except subprocess.CalledProcessError as exc:
        message = exc.stderr.strip() or "Git could not inspect this repository"
        raise ValueError(message) from exc
