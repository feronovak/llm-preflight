"""Which files of a project are read. Git is started by `run_git` only."""

from __future__ import annotations

import os
import stat
import subprocess  # nosec B404  # only CalledProcessError is used; run_git starts Git
from pathlib import Path

from .. import constants
from ..git import run_git, unopened_directories
from ..model_data import active
from ..redaction import redact_secrets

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
ENV_TEMPLATES = {".env.dist", ".env.example", ".env.sample", ".env.template"}
SKIP_PARTS = {".git", ".venv", "venv", "node_modules", "__pycache__", "results"}
_GIT_REASON_LIMIT = 120


def is_source(path: Path) -> bool:
    return (
        path.suffix.casefold() in SOURCE_SUFFIXES
        or path.name.casefold() in ENV_TEMPLATES
    )


def display_path(path: Path | str) -> str:
    """A file system or Git path as UTF-8 text; bytes that are not UTF-8 become
    backslash escapes, since a lone surrogate is invalid in JSON output."""
    return os.fsencode(path).decode("utf-8", "backslashreplace")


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
    folders: dict[str, bool] = {}
    files = sorted(
        candidate
        for candidate in selected
        if is_source(candidate)
        and not _is_skipped(candidate, root)
        and _may_be_file(candidate)
        and _is_audited(candidate, root, folders)
    )
    closed = {folder for folder in unlisted if not _is_skipped(folder, root)}
    return files, len(closed), file_selection, reason


def _is_skipped(path: Path, root: Path) -> bool:
    parts, top = path.parts, root.parts
    if parts[: len(top)] != top:  # `relative_to` is slow
        parts, top = path.relative_to(root).parts, ()
    return not SKIP_PARTS.isdisjoint(parts[len(top) :])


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


def _is_audited(path: Path, root: Path, folders: dict[str, bool]) -> bool:
    """Whether a selected file is inside root and is not models data.

    `folders` keeps whether each folder is inside root: a file that is not a symlink
    itself is where its folder is.
    """
    try:
        if os.path.islink(path):  # `Path.is_symlink` raises, before Python 3.14
            inside = path.resolve().is_relative_to(root)
        else:
            folder = os.path.dirname(path)
            if folder not in folders:
                folders[folder] = Path(folder).resolve().is_relative_to(root)
            inside = folders[folder]
        return inside and not _is_models_data(path)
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
