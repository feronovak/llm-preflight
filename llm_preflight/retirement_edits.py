"""Stage retirement edits beside their destinations and undo a failed publication."""

from __future__ import annotations

import os
import stat
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path


@dataclass
class _Edit:
    path: Path
    original: bytes | None
    content: bytes
    private: bool


def _stage(stack: ExitStack, edit: _Edit) -> tuple[Path, Path | None]:
    path = edit.path
    folder = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=path.parent)))
    staged = folder / "new"
    staged.write_bytes(edit.content)
    backup = None
    if edit.original is not None:
        mode = stat.S_IMODE(path.stat().st_mode) & 0o777
        if not mode & 0o222 or not os.access(path, os.W_OK):
            raise ValueError(f"cannot write {path}")
        backup = folder / "original"
        os.link(path, backup)
        if not edit.private:
            staged.chmod(mode)
    if edit.private:
        staged.chmod(0o600)
    return staged, backup


def _restore(path: Path, backup: Path | None) -> None:
    if backup is None:
        path.unlink()
    else:
        os.replace(backup, path)


class EditBatch:
    """Check all files before replacing the first. Each rename stays on one filesystem."""

    def __init__(self) -> None:
        self._edits: dict[Path, _Edit] = {}

    def add(
        self,
        path: Path,
        content: bytes,
        *,
        original: bytes | None = None,
        private: bool = False,
    ) -> None:
        if path.is_symlink():
            raise ValueError(f"cannot replace symbolic link {path}")
        path = path.resolve()
        if path in self._edits:
            raise ValueError(f"multiple outputs would overwrite {path}")
        if original is None and path.exists():
            original = path.read_bytes()
        self._edits[path] = _Edit(path, original, content, private)

    def publish(self) -> None:
        with ExitStack() as cleanup, ExitStack() as rollback:
            ready = [(edit, *_stage(cleanup, edit)) for edit in self._edits.values()]
            for edit, staged, backup in ready:
                path = edit.path
                current = path.read_bytes() if path.exists() else None
                if path.is_symlink() or current != edit.original:
                    raise ValueError(f"file changed while preparing edits: {path}")
                os.replace(staged, path)
                rollback.callback(_restore, path, backup)
            rollback.pop_all()
