import hashlib
import os
import stat

import pytest

from llm_preflight.private_files import file_sha256, write_private_text


def test_write_private_text_creates_an_owner_only_file(tmp_path):
    path = tmp_path / "new" / "state.json"

    write_private_text(path, "data\n", label="state")

    assert path.read_text() == "data\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert [entry.name for entry in path.parent.iterdir()] == ["state.json"]


def test_write_private_text_replaces_an_existing_file_with_owner_only_mode(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("old")
    path.chmod(0o644)

    write_private_text(path, "new", label="state")

    assert path.read_text() == "new"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_write_private_text_refuses_a_symbolic_link_and_leaves_its_target(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("keep")
    target.chmod(0o644)
    link = tmp_path / "watch.json"
    os.symlink(target, link)

    with pytest.raises(
        ValueError, match=r"watch.json path must not be a symbolic link"
    ):
        write_private_text(link, "new", label="watch.json")

    assert target.read_text() == "keep"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_write_private_text_keeps_the_mode_of_an_existing_parent(tmp_path):
    directory = tmp_path / ".llm-preflight"
    directory.mkdir()
    directory.chmod(0o755)

    write_private_text(directory / "state.json", "data\n", label="state")

    assert stat.S_IMODE(directory.stat().st_mode) == 0o755


@pytest.mark.parametrize("size", [0, 1, (1 << 16) + 1])
def test_file_sha256_matches_the_digest_of_the_whole_file(tmp_path, size):
    path = tmp_path / "data.bin"
    path.write_bytes(b"\xff" * size)

    assert file_sha256(path) == hashlib.sha256(b"\xff" * size).hexdigest()
