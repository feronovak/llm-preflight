import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "lock_hashes", Path("scripts/lock_hashes.py")
)
lock_hashes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lock_hashes)

A = "ab" * 32
B = "cd" * 32


def fake(name, version):
    return [A, B]


def test_every_listed_file_gets_one_hash():
    out = lock_hashes.render("# note\nfoo==1.0\n", fake)

    expected = f"# note\nfoo==1.0 \\\n    --hash=sha256:{A} \\\n    --hash=sha256:{B}\n"
    assert out == expected


def test_render_is_idempotent_and_replaces_old_hashes():
    once = lock_hashes.render("foo==1.0\n", fake)
    stale = once.replace(A, "ef" * 32)

    assert lock_hashes.render(once, fake) == once
    assert lock_hashes.render(stale, fake) == once


def test_unpinned_line_is_refused():
    with pytest.raises(ValueError, match="name==version"):
        lock_hashes.render("foo>=1.0\n", fake)


def test_version_without_files_is_refused():
    with pytest.raises(ValueError, match="no files"):
        lock_hashes.render("foo==1.0\n", lambda name, version: [])
