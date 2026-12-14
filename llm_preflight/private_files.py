from __future__ import annotations

import os
import tempfile
from pathlib import Path
from types import ModuleType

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
