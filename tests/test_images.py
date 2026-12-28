import base64
import hashlib
import json
import sys
from datetime import date

import pytest

from llm_preflight.approval import plan_sha256
from llm_preflight.cli import main
from llm_preflight.config import load_prepared_config
from llm_preflight.images import prepare_image_inputs
from llm_preflight.mcp import _response
from llm_preflight.plan import dry_run_plan


def _png(width: int = 1, height: int = 1) -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
    )


@pytest.mark.parametrize(
    ("name", "data", "mime_type", "dimensions"),
    [
        ("image.gif", b"GIF89a\x02\x00\x03\x00", "image/gif", (2, 3)),
        (
            "image.jpg",
            b"\xff\xd8\xff\xc0\x00\x11\x08\x00\x02\x00\x03" + b"\x00" * 10,
            "image/jpeg",
            (3, 2),
        ),
        (
            "image.webp",
            b"RIFF\x00\x00\x00\x00WEBPVP8X" + b"\x00" * 8 + b"\x01\x00\x00\x02\x00\x00",
            "image/webp",
            (2, 3),
        ),
    ],
)
def test_prepare_image_inputs_accepts_supported_non_png_headers(
    tmp_path, name, data, mime_type, dimensions
):
    (tmp_path / name).write_bytes(data)
    request = {"input_images": [{"path": name, "mime_type": mime_type}]}

    prepare_image_inputs(request, tmp_path, "request")

    assert (
        request["input_images"][0]["width"],
        request["input_images"][0]["height"],
    ) == dimensions


def test_prepare_image_inputs_rejects_empty_absolute_and_symlink_escape(tmp_path):
    outside = tmp_path.parent / "outside.png"
    outside.write_bytes(_png())
    link = tmp_path / "escape.png"
    link.symlink_to(outside)

    with pytest.raises(ValueError, match="non-empty list"):
        prepare_image_inputs({"input_images": []}, tmp_path, "request")
    with pytest.raises(ValueError, match="must be relative"):
        prepare_image_inputs(
            {"input_images": [{"path": str(outside), "mime_type": "image/png"}]},
            tmp_path,
            "request",
        )
    with pytest.raises(ValueError, match="must stay within the config directory"):
        prepare_image_inputs(
            {"input_images": [{"path": "escape.png", "mime_type": "image/png"}]},
            tmp_path,
            "request",
        )


def test_prepare_image_inputs_rejects_byte_and_pixel_limits(tmp_path, monkeypatch):
    from llm_preflight import images

    image = tmp_path / "image.png"
    image.write_bytes(_png() + b"padding")
    monkeypatch.setattr(images, "MAX_IMAGE_BYTES", 20)

    with pytest.raises(ValueError, match="between 1 byte"):
        prepare_image_inputs(
            {"input_images": [{"path": "image.png", "mime_type": "image/png"}]},
            tmp_path,
            "request",
        )

    monkeypatch.setattr(images, "MAX_IMAGE_BYTES", 10 * 1024 * 1024)
    image.write_bytes(_png(10_000, 10_000))
    with pytest.raises(ValueError, match="pixel safety limit"):
        prepare_image_inputs(
            {"input_images": [{"path": "image.png", "mime_type": "image/png"}]},
            tmp_path,
            "request",
        )


def _data_url_config(tmp_path):
    encoded = base64.b64encode(_png()).decode("ascii")
    image = {"data_url": f"data:image/png;base64,{encoded}"}
    config = {
        "prompt": "Describe the image.",
        "request": {"input_images": [image], "_why": "one tiny fixture"},
        "models": [
            {
                "provider": "openai_compatible",
                "model": "m",
                "base_url": "https://llm.example.com/v1",
                "input_cost_per_million": 1,
                "output_cost_per_million": 1,
            }
        ],
    }
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path, encoded


def _assert_no_image_bytes(plan, printed, encoded):
    assert encoded not in printed
    assert "_data_base64" not in printed
    (image,) = plan["request"]["input_images"]
    assert image["sha256"] == hashlib.sha256(_png()).hexdigest()
    assert (image["width"], image["height"]) == (1, 1)
    assert plan["request"]["_why"] == "one tiny fixture"


@pytest.mark.parametrize("receipt", [False, True], ids=["plain", "receipt"])
def test_a_printed_plan_holds_no_image_bytes(tmp_path, monkeypatch, capsys, receipt):
    path, encoded = _data_url_config(tmp_path)
    flags = []
    if receipt:
        flags = ["--approval-receipt", str(tmp_path / "ok.json")]
        flags += [
            "--approval-note",
            "read",
            "--approval-expires-at",
            "2999-01-01T00:00:00Z",
        ]
    argv = ["llm-preflight", str(path), "--dry-run", "--json", *flags]
    monkeypatch.setattr(sys, "argv", argv)

    main()

    printed = capsys.readouterr().out
    payload = json.loads(printed)
    _assert_no_image_bytes(payload["plan"] if receipt else payload, printed, encoded)


def test_the_mcp_plan_holds_no_image_bytes(tmp_path):
    _, encoded = _data_url_config(tmp_path)
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "dry_run_plan", "arguments": {"config": "benchmark.json"}},
    }

    response = _response(request, tmp_path)

    plan = response["result"]["structuredContent"]
    _assert_no_image_bytes(plan, json.dumps(response), encoded)


def test_a_receipt_for_a_data_url_config_still_verifies(tmp_path):
    path, _ = _data_url_config(tmp_path)

    plan = dry_run_plan(load_prepared_config(path), None, today=date(2026, 12, 28))

    pinned = "f1366f4beff5d6a3048fc2d335b0f429130e943b24daa00d4ad2d47b8f5b48a8"  # pragma: allowlist secret
    assert plan_sha256(plan) == pinned
