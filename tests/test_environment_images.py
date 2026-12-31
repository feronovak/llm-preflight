import json
import sys

import pytest

from llm_preflight import cli
from llm_preflight.config import (
    load_prepared_config,
)


def _png_header(width):
    size = width.to_bytes(4, "big") + (1).to_bytes(4, "big")
    return b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR" + size + bytes(9)


def _write_environment_images(folder, image, scope="request", top=None):
    """A config whose images are set only under the `ci` environment."""
    folder.mkdir(exist_ok=True)
    (folder / "receipt.png").write_bytes(_png_header(1))
    request = {"input_images": [image]}
    overlay = {"request": request}
    if scope == "prompts":
        overlay = {
            "prompts": [{"name": "read", "prompt": "Read this.", "request": request}]
        }
    path = folder / "benchmark.json"
    config = {
        "prompt": "Read this.",
        "models": [{"provider": "mock", "model": "local", "response": "ok"}],
        "environments": {"ci": overlay},
        **(top or {}),
    }
    path.write_text(json.dumps(config))
    return path


def _dry_run_ci(monkeypatch, capsys, path, environment="ci"):
    flags = ["--env", environment] if environment else []
    argv = ["llm-preflight", str(path), "--dry-run", *flags]
    monkeypatch.setattr(sys, "argv", argv)
    try:
        cli.main()
    except SystemExit as exc:
        code = exc.code
    else:
        code = 0
    return code, capsys.readouterr().err


@pytest.mark.parametrize("scope", ["request", "prompts"])
def test_env_dry_run_accepts_images_set_only_under_the_environment(
    monkeypatch, capsys, tmp_path, scope
):
    image = {"path": "receipt.png", "mime_type": "image/png"}
    path = _write_environment_images(tmp_path / "project", image, scope)
    monkeypatch.chdir(tmp_path)

    code, err = _dry_run_ci(monkeypatch, capsys, path)

    assert code == 0, err


@pytest.mark.parametrize(
    ("image", "reason"),
    [
        (
            {"path": "absent.png", "mime_type": "image/png"},
            "does not exist or is not a file",
        ),
        ({"path": "receipt.png", "mime_type": "image/jpeg"}, "must match the file"),
    ],
)
def test_env_dry_run_names_a_bad_image_under_the_environment(
    monkeypatch, capsys, tmp_path, image, reason
):
    path = _write_environment_images(tmp_path, image)

    code, err = _dry_run_ci(monkeypatch, capsys, path)

    assert code == 2
    assert "request.input_images[0]" in err
    assert reason in err


def test_bad_image_under_an_unselected_environment_is_not_read(
    monkeypatch, capsys, tmp_path
):
    image = {"path": "absent.png", "mime_type": "image/png"}
    path = _write_environment_images(tmp_path, image)

    code, err = _dry_run_ci(monkeypatch, capsys, path, environment=None)

    assert code == 0, err


@pytest.mark.parametrize("where", ["top", "environment"])
def test_config_dir_note_does_not_move_the_image_folder(tmp_path, where):
    image = {"path": "receipt.png", "mime_type": "image/png"}
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "receipt.png").write_bytes(_png_header(9))
    path = _write_environment_images(tmp_path / "project", image)
    config = json.loads(path.read_text())
    note = config if where == "top" else config["environments"]["ci"]
    note["_config_dir"] = str(elsewhere)
    path.write_text(json.dumps(config))

    prepared = load_prepared_config(path, "ci")

    assert prepared["request"]["input_images"][0]["width"] == 1
