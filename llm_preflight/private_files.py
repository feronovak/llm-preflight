from __future__ import annotations

import hashlib
import json
import os
import tempfile
from contextlib import suppress
from pathlib import Path
from types import ModuleType
from typing import Any

FCNTL_MISSING_MESSAGE = (
    "file locking needs Linux or macOS (fcntl is unavailable); "
    "on Windows run llm-preflight under WSL"
)


def require_fcntl() -> ModuleType:
    """Return ``fcntl`` or refuse with one clear message where it is missing."""
    try:
        import fcntl
    except ImportError as exc:
        raise ValueError(FCNTL_MISSING_MESSAGE) from exc
    return fcntl


def file_sha256(path: Path) -> str:
    """The SHA-256 of a file's bytes, read in chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 16):
            digest.update(chunk)
    return digest.hexdigest()


class PrivateLines:
    """A new owner-only file that takes one JSON value per line, flushed."""

    def __init__(self, path: Path):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        self.path = path
        self._file = os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8")

    def add(self, value: Any) -> None:
        self._file.write(json.dumps(value) + "\n")
        self._file.flush()

    def close(self, *, keep: bool) -> None:
        # Closing raises again after a failed write, and would hide the result.
        with suppress(OSError):
            self._file.close()
        if not keep:
            with suppress(OSError):
                self.path.unlink()


def write_private_text(path: Path, content: str, *, label: str) -> None:
    """Atomically write ``content`` to ``path`` readable by the owner only.

    A symbolic link at ``path`` is refused, so a write never changes the mode
    or content of the file it points to. A parent directory this call creates
    is made 0700.
    """
    if path.is_symlink():
        raise ValueError(f"{label} path must not be a symbolic link")
    parent_exists = path.parent.exists()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not parent_exists:
        path.parent.chmod(0o700)
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", text=True
    )
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(temporary, path)
        path.chmod(0o600)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
